"""Release evidence must stay inside the repository the process actually serves.

The foundation station keeps its own repository. A derived application, including
one installed before preview environment metadata existed, must not inherit that
repository, its branch tips, or its ancestry cache.
"""
import json
import subprocess

import pytest

from app import release_acceptance as acceptance

FOUNDATION = "layho/web-app-init-base-env"
HUNTER = "layho/xz-ti-hunter"
PROBE = "layho/issue513-lifecycle-probe"
HEAD = "1" * 40
BASE = "2" * 40
TREE = "3" * 40
TIPS = {
    (FOUNDATION, "main"): "a" * 40,
    (FOUNDATION, "preview"): "b" * 40,
    (HUNTER, "main"): "c" * 40,
    (HUNTER, "preview"): "d" * 40,
    (PROBE, "main"): "e" * 40,
    (PROBE, "preview"): "f" * 40,
}


def _write_metadata(path, repo, domain, environments=None):
    payload = {"repository": repo, "domain": domain}
    if environments is not None:
        payload["environments"] = environments
    path.write_text(json.dumps(payload), encoding="utf-8")


def _use_foundation(monkeypatch, metadata):
    monkeypatch.setattr("app.pr_tracking.METADATA", metadata)
    monkeypatch.setenv("APP_BASE_PREVIEW", "1")
    monkeypatch.setenv("APP_PUBLIC_ORIGIN", "https://base.layho.com")
    monkeypatch.setenv("APP_GITHUB_FEEDBACK_TOKEN", "test-only")
    monkeypatch.delenv("TRACK_BRANCH", raising=False)
    monkeypatch.delenv("APP_INIT_PORT", raising=False)


def _use_derived(monkeypatch, metadata, origin, port):
    monkeypatch.setattr("app.pr_tracking.METADATA", metadata)
    monkeypatch.delenv("APP_BASE_PREVIEW", raising=False)
    monkeypatch.setenv("TRACK_BRANCH", "preview")
    monkeypatch.setenv("APP_PUBLIC_ORIGIN", origin)
    monkeypatch.setenv("APP_INIT_PORT", str(port))
    monkeypatch.setenv("APP_FORGE_TOKEN", "test-only")


def _forge(monkeypatch):
    monkeypatch.setenv("APP_FORGE_PROVIDER", "gitea")
    monkeypatch.setenv("APP_FORGE_BASE_URL", "http://127.0.0.1:3000/api/v1")


def test_foundation_and_two_derived_apps_do_not_share_release_identity(monkeypatch, tmp_path):
    import app.pr_tracking as tracking
    from app import main

    _forge(monkeypatch)
    monkeypatch.setattr(acceptance, "RECEIPTS", tmp_path / "receipts")
    monkeypatch.setattr(acceptance, "ANCESTRY_CACHE", tmp_path / "ancestry.json")
    monkeypatch.setattr(acceptance.subprocess, "run", lambda args, **kwargs:
                        subprocess.CompletedProcess(args, 128))
    hunter_meta = tmp_path / "hunter.json"
    probe_meta = tmp_path / "probe.json"
    # Legacy installs have repository and domain, and no environments record.
    _write_metadata(hunter_meta, HUNTER, "hunter.layho.com")
    _write_metadata(probe_meta, PROBE, "lifecycle-probe.layho.com", {
        "preview": {"domain": "pre-lifecycle-probe.layho.com",
                    "public_origin": "https://pre-lifecycle-probe.layho.com"},
    })
    calls = []

    def github(path, data=None, *, consumer="delivery"):
        calls.append(path)
        if not path.startswith("/repos/"):
            raise AssertionError(path)
        owner, name, leaf = path[len("/repos/"):].split("/", 2)
        repo = owner + "/" + name
        if leaf.startswith("branches/"):
            return {"commit": {"sha": TIPS[(repo, leaf.split("/", 1)[1])]}}
        if leaf.startswith("compare/"):
            return {"status": "diverged", "total_commits": 1, "commits": [
                {"sha": "9" * 40, "commit": {"message": "Record release 0.1.1"}}]}
        if leaf.startswith("git/commits/"):
            sha = leaf.rsplit("/", 1)[1]
            return {"sha": sha, "parents": [{"sha": BASE}, {"sha": HEAD}],
                    "tree": {"sha": TREE}}
        if leaf == f"commits/{HEAD}/statuses?per_page=100":
            preview = TIPS[(repo, "preview")]
            return [{"context": acceptance.ACTIONS_CONTEXT, "status": "success", "id": 1,
                     "created_at": "2026-12-21T00:00:00+00:00",
                     "description": (f"run=9 job=exact-candidate head={HEAD} base={BASE} "
                                     f"merge={preview} tree={TREE}")}]
        if leaf.startswith("pulls?") or "/pulls" in leaf or leaf.endswith("/pull"):
            return []
        raise AssertionError(path)

    monkeypatch.setattr(acceptance, "github", github)

    def prove(repo):
        start = len(calls)
        preview = TIPS[(repo, "preview")]
        main_sha = TIPS[(repo, "main")]
        state = acceptance.state(preview)
        ready = acceptance.acceptance_readiness(
            preview, "0.1.1", "0.1.1", [{"code": "install_ok", "sha": preview}])
        listed = main.acceptance_feature_list(
            {"enabled": True, "main_sha": main_sha}, preview)
        used = calls[start:]
        assert used
        assert all(path.startswith(f"/repos/{repo}/") for path in used)
        for other in (FOUNDATION, HUNTER, PROBE):
            if other != repo:
                assert all(other not in path for path in used)
        assert state == {"enabled": True, "state": "not_requested",
                         "main_sha": main_sha, "is_published": False}
        assert ready["ready"] is True
        assert ready["preview_sha"] == preview
        assert listed["features_unavailable"] is False
        assert state["state"] != "unknown"
        assert acceptance._feature_url("gitea", 49) == f"http://127.0.0.1:3000/{repo}/pulls/49"
        assert acceptance._feature_url("github", 445) == (
            "https://github.com/layho/web-app-init-base-env/pull/445")
        assert str(acceptance.REPO) == repo
        assert acceptance.REPO == acceptance.FOUNDATION_REPO
        assert ((repo, "preview") == (acceptance.REPO, "preview")) is (
            repo == acceptance.FOUNDATION_REPO)
        from app.forge_provider import issue_web_url
        assert issue_web_url(acceptance.REPO, 49) == f"http://127.0.0.1:3000/{repo}/issues/49"
        assert main.forge_page_url(49, "issues") == f"http://127.0.0.1:3000/{repo}/issues/49"
        return preview

    # Derived metadata is already on disk. The foundation station must ignore it.
    _use_foundation(monkeypatch, hunter_meta)
    assert tracking.target() == (FOUNDATION, "preview")
    foundation_preview = prove(FOUNDATION)

    _use_derived(monkeypatch, hunter_meta, "https://pre-hunter.layho.com", 20865)
    assert tracking.target() == (HUNTER, "preview")
    hunter_preview = prove(HUNTER)
    assert hunter_preview != foundation_preview

    _use_derived(monkeypatch, probe_meta, "https://pre-lifecycle-probe.layho.com", 20866)
    assert tracking.target() == (PROBE, "preview")
    probe_preview = prove(PROBE)
    assert len({foundation_preview, hunter_preview, probe_preview}) == 3

    _use_derived(monkeypatch, hunter_meta, "https://hunter.layho.com", 20865)
    assert tracking.target() is None
    assert acceptance.bound_repository() is None
    before = len(calls)
    with pytest.raises(acceptance.AcceptanceError, match="GH-REPO"):
        acceptance.ref("preview")
    assert calls[before:] == []
    assert acceptance._feature_url("gitea", 49) is None
    assert str(acceptance.REPO) == ""
    assert (HUNTER, "preview") != (acceptance.REPO, "preview")
    assert main.forge_page_url(49, "issues") is None


def test_ancestry_cache_key_includes_the_serving_repository(monkeypatch, tmp_path):
    ancestor, descendant = "a" * 40, "b" * 40
    metadata = tmp_path / "hunter.json"
    _write_metadata(metadata, HUNTER, "hunter.layho.com")
    _forge(monkeypatch)
    monkeypatch.setattr(acceptance, "ANCESTRY_CACHE", tmp_path / "ancestry.json")
    monkeypatch.setattr(acceptance.subprocess, "run", lambda args, **kwargs:
                        subprocess.CompletedProcess(args, 128))
    answers = {}

    def github(path, data=None, *, consumer="delivery"):
        if path not in answers:
            raise AssertionError(path)
        return answers[path]

    monkeypatch.setattr(acceptance, "github", github)
    _use_foundation(monkeypatch, metadata)
    answers[f"/repos/{FOUNDATION}/compare/{descendant}...{ancestor}"] = {"status": "behind"}
    assert acceptance.contains(ancestor, descendant) is True
    _use_derived(monkeypatch, metadata, "https://pre-hunter.layho.com", 20865)
    answers[f"/repos/{HUNTER}/compare/{descendant}...{ancestor}"] = {"status": "diverged"}
    assert acceptance.contains(ancestor, descendant) is False


def test_release_evidence_follows_the_bound_repository_only(monkeypatch, tmp_path):
    from scripts import sync_development_tasks

    metadata = tmp_path / "hunter.json"
    _write_metadata(metadata, HUNTER, "hunter.layho.com")
    _forge(monkeypatch)
    monkeypatch.setattr(sync_development_tasks.development_tasks, "parse_issue",
                        lambda *_args: {"ok": True})
    monkeypatch.setattr(acceptance, "collect_release_evidence",
                        lambda *_args: {"decision": "accepted"})
    issue = {"number": 7, "comments": 0}

    def request(*_args):
        raise AssertionError("evidence collection is local")

    _use_derived(monkeypatch, metadata, "https://pre-hunter.layho.com", 20865)
    own = sync_development_tasks.fetch_task(issue, HUNTER, request)
    foreign = sync_development_tasks.fetch_task(issue, FOUNDATION, request)
    assert own["release_evidence"] == {"decision": "accepted"}
    assert "release_evidence" not in foreign

    _use_foundation(monkeypatch, metadata)
    base = sync_development_tasks.fetch_task(issue, FOUNDATION, request)
    other = sync_development_tasks.fetch_task(issue, PROBE, request)
    assert base["release_evidence"] == {"decision": "accepted"}
    assert "release_evidence" not in other
