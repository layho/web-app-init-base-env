from datetime import datetime, timezone
import os
from app import pr_tracking as p
from app import development_tasks

H, B, M = "a"*40, "b"*40, "c"*40

def status(state, at, base=B, phase="passed", merge=M):
    return {"context": p.CONTEXT, "state": state, "created_at": at, "description": f"base={base} merge={merge} {phase}"}

def test_exact_base_and_attempt():
    statuses = [status("success", "2026-11-22T03:15:20Z"),
                status("pending", "2026-11-22T03:14:50Z", phase="pending", merge="unknown"),
                status("failure", "2026-11-22T03:10:00Z", phase="pytest-failed")]
    result = p.evidence(statuses, B)
    assert result["duration_seconds"] == 30 and result["state"] == "success"
    assert p.evidence(statuses, H)["state"] == "unknown"
    assert p.evidence(statuses[:1], B)["duration_seconds"] is None

def test_log_only_safe_exact_attempt(tmp_path, monkeypatch):
    monkeypatch.setattr(p, "LOG_ROOT", tmp_path)
    path = tmp_path / f"layho--web-app-init-base-env-19-{H[:12]}-{B[:12]}.log"
    path.write_text("+ git init --bare repo\nsecret-example-never-return\n1 failed in 1.0s\n+ git init --bare repo\n45 passed, 2 skipped in 4.20s\nsecret-example-never-return")
    ts = datetime(2026,11,22,3,15,19,tzinfo=timezone.utc).timestamp()
    os.utime(path,(ts,ts))
    test = p.evidence([status("success","2026-11-22T03:15:20Z"), status("pending","2026-11-22T03:14:50Z",phase="pending",merge="unknown")],B)
    result = p.log_summary(19,H,B,test)
    assert result["pytest"] == {"passed":45,"skipped":2}
    assert "secret-example" not in str(result)
    assert p.log_summary(20,H,B,test) is None
    os.utime(path,(ts-1000,ts-1000))
    assert p.log_summary(19,H,B,test) is None
    path.unlink()
    other=tmp_path/"different"
    other.write_text("secret")
    path.symlink_to(other)
    assert p.log_summary(19,H,B,test) is None


def test_app_init_metadata_enables_generic_tracking(tmp_path, monkeypatch):
    import json
    repo = "layho/macmini-office-app-panel"
    path = tmp_path / ".app-init.json"
    path.write_text(json.dumps({"repository": repo, "domain": "panel.layho.com",
                                "foundation": {"version": "0.1.23"}}))
    monkeypatch.setattr(p, "METADATA", path)
    monkeypatch.delenv("APP_BASE_PREVIEW", raising=False)
    monkeypatch.setenv("APP_PUBLIC_ORIGIN", "https://panel.layho.com")
    assert p.enabled()
    assert p.target() == (repo, "main")
    assert p.log_summary(5, H, B, {"state": "unknown"}, repo) is None
    monkeypatch.setenv("APP_PUBLIC_ORIGIN", "https://other.layho.com")
    assert not p.enabled()


def test_legacy_preview_without_environment_record_uses_derived_host(tmp_path, monkeypatch):
    import json
    repo = "layho/macmini-office-app-panel"
    path = tmp_path / ".app-init.json"
    path.write_text(json.dumps({"repository": repo, "domain": "panel.layho.com"}))
    monkeypatch.setattr(p, "METADATA", path)
    monkeypatch.delenv("APP_BASE_PREVIEW", raising=False)
    monkeypatch.setenv("TRACK_BRANCH", "preview")
    monkeypatch.setenv("APP_PUBLIC_ORIGIN", "https://pre-panel.layho.com")
    assert p.target() == (repo, "preview")
    monkeypatch.setenv("APP_PUBLIC_ORIGIN", "https://panel.layho.com")
    assert p.target() is None
    path.write_text(json.dumps({
        "repository": repo, "domain": "panel.layho.com",
        "environments": {"preview": {
            "domain": "pre-panel.layho.com",
            "public_origin": "https://elsewhere.example"}}}))
    monkeypatch.setenv("APP_PUBLIC_ORIGIN", "https://pre-panel.layho.com")
    assert p.target() is None
    path.write_text(json.dumps({"repository": repo, "domain": "pre-panel.layho.com"}))
    monkeypatch.setenv("APP_PUBLIC_ORIGIN", "https://pre-pre-panel.layho.com")
    assert p.target() is None


def test_base_preview_uses_preview_and_invalid_metadata_is_rejected(tmp_path, monkeypatch):
    import json
    path = tmp_path / ".app-init.json"
    monkeypatch.setattr(p, "METADATA", path)
    monkeypatch.setenv("APP_BASE_PREVIEW", "1")
    monkeypatch.setenv("APP_PUBLIC_ORIGIN", "https://base.layho.com")
    assert p.target() == (p.REPO, "preview")
    monkeypatch.delenv("APP_BASE_PREVIEW")
    path.write_text(json.dumps({"repository": "../other", "domain": "base.layho.com"}))
    assert p.target() is None


def test_collect_normal_app_prs_exact_main_without_cross_repo():
    repo = "layho/macmini-office-app-panel"
    calls = []
    def github(method, path, data=None):
        calls.append(path)
        if path.endswith("/branches/main") or path.endswith("/branches/preview"):
            return {"commit": {"sha": B}}
        if "/pulls?" in path:
            return [
                {"number": 9, "title": "Panel fix", "state": "open",
                 "base": {"ref": "main", "sha": B},
                 "head": {"sha": H, "repo": {"full_name": repo}},
                 "draft": False, "merged_at": None, "merge_commit_sha": None},
                {"number": 10, "title": "Preview delivery", "state": "open",
                 "base": {"ref": "preview", "sha": B},
                 "head": {"sha": H, "repo": {"full_name": repo}},
                 "draft": False, "merged_at": None, "merge_commit_sha": None},
                {"number": 11, "title": "Other repository", "state": "open",
                 "base": {"ref": "preview", "sha": B},
                 "head": {"sha": H, "repo": {"full_name": "other/repo"}},
                 "draft": False, "merged_at": None, "merge_commit_sha": None},
            ]
        if path.endswith("/pulls/9"):
            return {"number": 9, "title": "Panel fix", "state": "open",
                    "base": {"ref": "main", "sha": B},
                    "head": {"sha": H, "repo": {"full_name": repo}},
                    "draft": False, "merged_at": None, "merge_commit_sha": None,
                    "mergeable": True, "mergeable_state": "clean"}
        if path.endswith("/pulls/10"):
            return {"number": 10, "title": "Preview delivery", "state": "open",
                    "base": {"ref": "preview", "sha": B},
                    "head": {"sha": H, "repo": {"full_name": repo}},
                    "draft": False, "merged_at": None, "merge_commit_sha": None}
        if path.endswith("/pulls/11"):
            return {"number": 11, "title": "Other repository", "state": "open",
                    "base": {"ref": "preview", "sha": B},
                    "head": {"sha": H, "repo": {"full_name": "other/repo"}},
                    "draft": False, "merged_at": None, "merge_commit_sha": None}
        if "/compare/" in path:
            return {"total_commits": 1}
        if path.endswith("/statuses?per_page=100"):
            return [status("success", "2026-11-22T03:15:20Z")]
        raise AssertionError(path)
    rows = p.collect(github, repo, "main")
    by_number = {row["number"]: row for row in rows}
    assert set(by_number) == {9, 10}
    assert by_number[9]["url"] == "https://github.com/" + repo + "/pull/9"
    assert by_number[10]["base_branch"] == "preview"
    assert all("other/repo" not in path for path in calls)
    assert rows[0]["test"]["state"] == "success"  # historical signal stays compatible
    assert rows[0]["test"]["receipt_diagnostic"]["reason"] == "test_receipt_creator_missing"
    assert not rows[0]["test"]["receipt_diagnostic"]["matches"]
    assert all("/repos/" + repo + "/" in u for u in calls)


def test_known_merge_candidate_rejects_a_different_terminal_status():
    repo = "layho/web-app-init-base-env"
    other = "d" * 40
    def github(method, path, data=None):
        if path.endswith("/branches/preview"):
            return {"commit": {"sha": B}}
        if path.endswith("/branches/main"):
            return {"commit": {"sha": B}}
        if "/pulls?" in path:
            return [{"number": 11, "title": "Exact merge", "state": "open",
                     "base": {"ref": "preview", "sha": B},
                     "head": {"sha": H, "repo": {"full_name": repo}},
                     "draft": False, "merged_at": None, "merge_commit_sha": other}]
        if path.endswith("/pulls/11"):
            return {"number": 11, "title": "Exact merge", "state": "open",
                    "base": {"ref": "preview", "sha": B},
                    "head": {"sha": H, "repo": {"full_name": repo}},
                    "draft": False, "merged_at": None, "merge_commit_sha": other,
                    "mergeable": True, "mergeable_state": "clean",
                    "user": {"login": "layho"}}
        if path.endswith("/statuses?per_page=100"):
            wrong = status("success", "2026-11-22T03:15:20Z", merge=M)
            exact = status("failure", "2026-11-22T03:16:20Z", merge=other, phase="pytest-failed")
            wrong["creator"] = exact["creator"] = {"login": "layho"}
            return [wrong, exact]
        if "/compare/" in path:
            return {"total_commits": 1}
        if path.endswith("/comments?per_page=100"):
            return []
        raise AssertionError(path)
    rows = p.collect(github, repo, "preview")
    assert rows[0]["test"]["state"] == "failure"
    assert rows[0]["test"]["tested_merge"] == other


def test_known_merge_candidate_does_not_revive_a_different_status():
    repo = "layho/web-app-init-base-env"
    other = "d" * 40
    def github(method, path, data=None):
        if path.endswith("/branches/preview"):
            return {"commit": {"sha": B}}
        if path.endswith("/branches/main"):
            return {"commit": {"sha": B}}
        if "/pulls?" in path:
            return [{"number": 12, "state": "open", "base": {"ref": "preview", "sha": B},
                     "head": {"sha": H, "repo": {"full_name": repo}},
                     "draft": False, "merged_at": None, "merge_commit_sha": other}]
        if path.endswith("/pulls/12"):
            return {"number": 12, "title": "Stale success", "state": "open",
                    "base": {"ref": "preview", "sha": B},
                    "head": {"sha": H, "repo": {"full_name": repo}},
                    "draft": False, "merged_at": None, "merge_commit_sha": other,
                    "mergeable": True, "mergeable_state": "clean"}
        if "/compare/" in path:
            return {"total_commits": 1}
        if path.endswith("/statuses?per_page=100"):
            stale = status("success", "2026-11-22T03:15:20Z", merge=M)
            stale["creator"] = {"login": "layho"}
            return [stale]
        raise AssertionError(path)
    rows = p.collect(github, repo, "preview")
    assert rows[0]["test"]["state"] == "unknown"


def test_delivered_open_pr_is_marked_already_in_preview():
    repo = "layho/web-app-init-base-env"
    def github(method, path, data=None):
        if path.endswith("/branches/preview"):
            return {"commit": {"sha": B}}
        if path.endswith("/branches/main"):
            return {"commit": {"sha": B}}
        if "/pulls?" in path:
            return [{"number": 93, "title": "Delivered PR", "state": "open",
                     "base": {"ref": "preview", "sha": B},
                     "head": {"sha": H, "repo": {"full_name": repo}},
                     "draft": False, "merged_at": None, "merge_commit_sha": None}]
        if path.endswith("/pulls/93"):
            return {"number": 93, "title": "Delivered PR", "state": "open",
                    "base": {"ref": "preview", "sha": B},
                    "head": {"sha": H, "repo": {"full_name": repo}},
                    "draft": False, "merged_at": None, "merge_commit_sha": None,
                    "mergeable": True, "mergeable_state": "clean",
                    "user": {"login": "layho"}}
        if "/compare/" in path:
            return {"total_commits": 0}
        if path.endswith("/statuses?per_page=100"):
            return []
        raise AssertionError(path)
    rows = p.collect(github, repo, "preview")
    assert len(rows) == 1
    assert rows[0]["delivered_preview"] is True
    assert rows[0]["published_in_main"] is True
    task = development_tasks.unified_tasks([], {"prs": rows})[0]
    assert task["delivery_state"] == "published"
    assert task["published_in_main"] is True
    assert task["delivery_status"] == "代码已正式发布 · 历史 PR 记录"
    assert task["status"] == "已完成"


def test_tracking_cache_never_leaks_another_application(tmp_path, monkeypatch):
    import json
    monkeypatch.setattr(p, "CACHE", tmp_path / "tracking.json")
    monkeypatch.setattr(p, "METADATA", tmp_path / ".app-init.json")
    monkeypatch.delenv("APP_BASE_PREVIEW", raising=False)
    monkeypatch.setenv("APP_PUBLIC_ORIGIN", "https://panel.layho.com")
    p.METADATA.write_text(json.dumps({"repository": "layho/macmini-office-app-panel",
                                      "domain": "panel.layho.com"}))
    p.CACHE.write_text(json.dumps({"synced_at": "2026-11-23T01:00:00+00:00",
                                   "repository": "layho/another-app", "branch": "main",
                                   "prs": [{"number": 1}]}))
    assert p.snapshot()["prs"] == []


def test_repository_validation_blocks_relative_segments():
    for bad in ("../other", "./other", "owner/..", "owner/.", "../..", "owner//repo", "owner/repo/extra", "owner/repo?x=1"):
        assert p.valid_repository(bad) is False, bad
    for good in ("layho/web-app-init-base-env", "layho/macmini-office-app-panel", "owner/.github"):
        assert p.valid_repository(good) is True, good


def test_dirty_draft_is_blocked_even_when_old_macci_was_successful():
    repo = "layho/web-app-init-base-env"
    new_base = "d" * 40
    calls = []
    def github(method, path, data=None):
        calls.append(path)
        if path.endswith("/branches/preview"):
            return {"commit": {"sha": new_base}}
        if path.endswith("/branches/main"):
            return {"commit": {"sha": new_base}}
        if "/pulls?state=all" in path:
            return [{"number": 71, "state": "open"}]
        if path.endswith("/pulls/71"):
            return {"number":71, "title":"PR conflict", "state":"open", "draft":True,
                    "mergeable":False, "mergeable_state":"dirty", "changed_files":1,
                    "base":{"ref":"preview", "sha": B},
                    "head":{"sha":H,"repo":{"full_name":repo}}}
        if "/pulls/71/files?" in path:
            return [{"filename":"app/main.py"}]
        if "/statuses?" in path:
            return [status("success", "2026-11-23T02:53:43Z", base=B)]
        raise AssertionError(path)
    rows = p.collect(github, repo, "preview")
    assert len(rows) == 1
    row = rows[0]
    assert row["merge_state"] == "draft"
    assert row["merge_blocked"] is True
    assert row["conflict"]["blocked"] is True
    assert row["conflict"]["base_sha"] == new_base
    assert row["conflict"]["candidate_files"] == ["app/main.py"]
    assert row["base"] == new_base
    assert row["test"]["state"] == "unknown"
    assert "/repos/" + repo + "/pulls/71" in calls


def test_explicit_related_issue_refs_from_office_panel_pr():
    assert p.explicit_issue_refs("Refs #2\nRelated #1") == [1, 2]
    assert p.explicit_issue_refs("related to #3 and closes #8") == [3, 8]
    assert p.explicit_issue_refs("arbitrary #23 is not an explicit link") == []


def test_github_failure_is_visible_when_exact_base_is_not_verified():
    statuses = [status("failure", "2026-11-23T07:26:00Z", base=H, phase="pytest-failed")]
    assert p.evidence(statuses, B)["state"] == "unknown"
    assert p.head_status_diagnostic(statuses) == {
        "state": "failure", "at": "2026-11-23T07:26:00Z"}
    # An unverified GitHub success signal must never become a verified pass.
    success = [status("success", "2026-11-23T07:27:00Z", base=H)]
    assert p.evidence(success, B)["state"] == "unknown"
    assert p.head_status_diagnostic(success)["state"] == "success"


def test_head_status_diagnostic_rejects_untrusted_contexts_and_bad_timestamps():
    statuses = [
        {"context": "unrelated/check", "state": "failure",
         "created_at": "2026-11-23T07:00:00Z"},
        {"context": p.CONTEXT, "state": "success", "created_at": "not-a-date"},
    ]
    assert p.head_status_diagnostic(statuses) == {"state": "unknown", "at": None}


def test_explicit_refresh_bypasses_five_minute_pr_tracking_cache(monkeypatch, tmp_path):
    import json
    monkeypatch.setattr(p, "CACHE", tmp_path / "pr-tracking.json")
    monkeypatch.setattr(p, "target", lambda: ("layho/macmini-office-app-panel", "main"))
    from datetime import datetime, timezone
    initial = {"synced_at": datetime.now(timezone.utc).isoformat(),
               "repository": "layho/macmini-office-app-panel", "branch": "main",
               "prs": [{"number": 5, "merge_state": "draft"}]}
    p.CACHE.write_text(json.dumps(initial))
    calls = []
    monkeypatch.setattr(p, "collect",
                        lambda github, repo, branch: calls.append((repo, branch))
                        or [{"number": 5, "merge_state": "merged"}])
    p.sync(lambda method, path: None)
    assert calls == []
    p.sync(lambda method, path: None, force=True)
    assert calls == [("layho/macmini-office-app-panel", "main")]
    saved = json.loads(p.CACHE.read_text())
    assert saved["prs"][0]["merge_state"] == "merged"


def test_all_pr_pages_include_old_tasks_and_deduplicate():
    calls = []
    pages = {1: [{"number": n} for n in range(1, 101)],
             2: [{"number": n} for n in range(100, 200)],
             3: [{"number": n} for n in range(200, 206)]}
    def github(method, path):
        page = int(path.rsplit("=", 1)[1])
        calls.append(page)
        return pages[page]
    rows = p.list_all_prs(github, "/repos/owner/repo")
    assert calls == [1, 2, 3]
    assert [r["number"] for r in rows] == list(range(205, 0, -1))


def test_pr_pagination_failure_preserves_previous_snapshot(tmp_path, monkeypatch):
    import json
    import pytest
    monkeypatch.setattr(p, "CACHE", tmp_path / "tracking.json")
    monkeypatch.setattr(p, "target", lambda: (p.REPO, "preview"))
    initial = {"synced_at": datetime.now(timezone.utc).isoformat(),
               "repository": p.REPO, "branch": "preview",
               "prs": [{"number": 1, "merge_state": "draft"}]}
    p.CACHE.write_text(json.dumps(initial))
    def github(method, path):
        if path.endswith("page=1"):
            return [{"number": n} for n in range(1, 101)]
        return {"message": "invalid page"}
    with pytest.raises(ValueError):
        p.sync(github, force=True)
    assert json.loads(p.CACHE.read_text()) == initial


def test_pr_pagination_rejects_repeated_full_page():
    import pytest
    with pytest.raises(ValueError, match="did not advance"):
        p.list_all_prs(lambda method, path: [{"number": n} for n in range(1, 101)],
                       "/repos/owner/repo")


def test_advisory_progress_is_exact_and_never_replaces_terminal_evidence():
    from datetime import datetime, timezone
    started="2026-11-22T03:14:50Z"
    receipt={"state":"pending","started_at":started}
    row={"context":"macmini/progress-v1","state":"pending","description":f"base={B} merge={M} dependencies","created_at":"2026-11-22T03:15:00Z","creator":{"login":"layho"}}
    now=datetime(2026,11,22,3,18,tzinfo=timezone.utc)
    result=p.advisory_progress([row],B,M,receipt,"layho",now)
    assert result["phase"]=="dependencies" and result["heartbeat_stale"]
    assert p.advisory_progress([row],B,H,receipt,"layho",now) is None
    assert p.advisory_progress([row],B,M,{"state":"success"},"layho",now) is None
    assert p.advisory_progress([row],B,M,receipt,"outsider",now) is None


def test_receipt_diagnostic_latest_identity_and_exact_candidate():
    good = {**status("success", "2026-11-22T03:15:20Z"), "creator": {"login": "layho"}}
    for rows, candidate, reason in [
        ([], M, "test_receipt_missing"),
        ([None], M, "test_status_response_invalid"),
        ([{**good, "creator": None}], M, "test_receipt_creator_missing"),
        ([{**good, "creator": {"login": "other"}}], M, "test_receipt_creator_untrusted"),
        ([{**good, "state": "pending"}, good], M, "test_receipt_not_success"),
        ([good], H, "test_receipt_candidate_mismatch"),
        ([good], None, "test_candidate_invalid"),
        ([{**good, "created_at": "invalid"}], M, "test_status_response_invalid"),
        ([{**good, "context": "github-ci"}], M, "test_receipt_missing"),
    ]:
        diagnostic = p.receipt_diagnostic(rows, B, candidate, "layho")
        assert diagnostic["reason"] == reason
        assert diagnostic["matches"] is False
    result = p.receipt_diagnostic([good], B, M, "layho")
    assert result == {"reason": None, "matches": True, "source": "github_raw_statuses",
                      "at": "2026-11-22T03:15:20+00:00"}
    assert "layho" not in str(result)



def test_gitea_receipt_diagnostic_allows_a_missing_creator(monkeypatch):
    monkeypatch.setenv("APP_FORGE_PROVIDER", "gitea")
    monkeypatch.setenv("APP_FORGE_BASE_URL", "http://127.0.0.1:3000/api/v1")
    tree = "e" * 40
    description = f"run=57 job=exact-candidate head={H} base={B} merge={M} tree={tree}"
    row = {"context": "delivery-ci/exact-candidate", "status": "success",
           "description": description, "creator": None,
           "created_at": "2026-12-07T08:27:35Z"}
    result = p.receipt_diagnostic([row], B, M, "layho")
    assert result["matches"] is True and result["reason"] is None
    assert result["source"] == "gitea_exact_candidate"
    assert "layho" not in str(result)
    foreign = {**row, "creator": {"username": "other"}}
    assert p.receipt_diagnostic([foreign], B, M, "layho")["reason"] == "test_receipt_creator_untrusted"
    assert p.receipt_diagnostic([status("success", "2026-12-07T08:27:35Z")], B, M, "layho")["reason"] == "test_receipt_missing"
    shown = p.evidence([row], B)
    assert shown["state"] == "success" and shown["tested_merge"] == M
    assert p.evidence([{**row, "description": description.replace(f"base={B}", f"base={H}")}], B)["state"] == "unknown"


def test_previous_pass_distinguishes_changed_base_from_current_evidence():
    good = {**status("success", "2026-12-03T07:41:24Z"), "creator": {"login": "layho"}}
    new_base = "d" * 40
    new_merge = "e" * 40
    assert p.historical_pass([good], new_base, new_merge, "layho") == {
        "base": B, "merge": M, "finished_at": "2026-12-03T07:41:24Z", "reason": "base_changed"}
    assert p.evidence([good], new_base)["state"] == "unknown"
    assert p.historical_pass([good], B, new_merge, "layho")["reason"] == "candidate_changed"
    assert p.historical_pass([good], B, M, "layho") is None
    assert p.historical_pass([good], B, None, "layho") is None
    assert p.historical_pass([{**good, "creator": {"login": "outsider"}}], new_base, new_merge, "layho") is None
    assert p.historical_pass([{**good, "created_at": "invalid"}], new_base, new_merge, "layho") is None
    assert p.historical_pass([{**good, "state": "failure"}], new_base, new_merge, "layho") is None
    assert p.historical_pass([{**good, "description": f"base={B} merge=unknown passed"}], new_base, new_merge, "layho") is None


def test_failure_detail_log_is_exact_and_filtered(tmp_path, monkeypatch):
    monkeypatch.setattr(p, "LOG_ROOT", tmp_path)
    log = tmp_path / f"layho--web-app-init-base-env-19-{H[:12]}-{B[:12]}.log"
    log.write_text("+ git init --bare older\nFAILED tests/old.py::test_old\n"
                   "+ git init --bare current\nE AssertionError: secret-private-value\n"
                   "E assert 1 == 2\nFAILED tests/test_example.py::test_example - secret-private-value\n"
                   "tests/test_example.py:42: AssertionError\n1 failed in 2.0s\n")
    ts = datetime(2026,11,22,3,15,19,tzinfo=timezone.utc).timestamp()
    os.utime(log,(ts,ts))
    test = p.evidence([status("failure","2026-11-22T03:15:20Z",phase="pytest-failed"),
                       status("pending","2026-11-22T03:14:50Z",phase="pending")],B)
    result = p.failure_log(19,H,B,test,p.REPO)
    assert "AssertionError" in result["lines"]
    assert "1 == 2" in result["lines"]
    assert "tests/test_example.py:42 AssertionError" in result["lines"]
    assert "test_old" not in str(result)
    assert "secret-private-value" not in str(result)
    assert p.failure_log(20,H,B,test,p.REPO) is None
    os.utime(log,(ts+1000,ts+1000))
    assert p.failure_log(19,H,B,test,p.REPO) is None


def test_exact_outbox_retry_uses_existing_sender_not_test_runner(tmp_path, monkeypatch):
    from app import release_acceptance
    import json
    import platform
    import subprocess
    from types import SimpleNamespace
    import pytest
    monkeypatch.setattr(p,"LOG_ROOT",tmp_path)
    monkeypatch.setattr(p,"target",lambda:(p.REPO,"preview"))
    monkeypatch.setattr(release_acceptance,"forge_provider",lambda:"github")
    monkeypatch.setattr(p,"read_snapshot",lambda:{"stale":False,"prs":[]})
    monkeypatch.setattr(p,"snapshot",lambda data=None:data or {})
    monkeypatch.setattr(p,"project_snapshot",lambda data=None:data or {})
    test = p.evidence([status("failure","2026-11-22T03:15:20Z",phase="pytest-failed"),
                       status("pending","2026-11-22T03:14:50Z",phase="pending")],B)
    row={"number":19,"head":H,"base":B,"merge_state":"open",
         "test":{**test,"tested_base":B}}
    cache={"stale":False,"prs":[row]}
    monkeypatch.setattr(p,"merge_active_snapshot",lambda data:cache)
    assert p.failure_delivery_detail(19,H,B)["delivery"]=="missing"
    with pytest.raises(ValueError):
        p.retry_failure_delivery(19,H,B)
    folder=tmp_path/"report-outbox"
    folder.mkdir(mode=0o700)
    run="d"*32
    report={"schema":1,"repository":p.REPO,"pr":19,"head":H,"base":B,"merge":M,
            "state":"failure","phase":"pytest-failed","run_id":run,
            "started_at":int(p.instant(test["started_at"]).timestamp()),
            "finished_at":int(p.instant(test["finished_at"]).timestamp()),"failures":[]}
    path=folder/(run+".json")
    path.write_text(json.dumps(report));path.chmod(0o600)
    assert p.failure_delivery_detail(19,H,B)["delivery"]=="queued"
    calls=[]
    monkeypatch.setattr(platform,"system",lambda:"Darwin")
    monkeypatch.setattr(os,"getuid",lambda:folder.stat().st_uid)
    monkeypatch.setattr(subprocess,"run",lambda args,**kwargs:calls.append(args) or SimpleNamespace(returncode=0))
    with pytest.raises(ValueError, match="不再由部署回执服务"):
        p.retry_failure_delivery(19,H,B)
    assert calls==[]
    with pytest.raises(ValueError):
        p.retry_failure_delivery(19,"e"*40,B)
    cache["stale"]=True
    with pytest.raises(ValueError):
        p.retry_failure_delivery(19,H,B)
    cache["stale"]=False
    row["test"]["failure_report"]={"run_id":run,"failures":[]}
    assert p.retry_failure_delivery(19,H,B)=={"state":"delivered"}
    assert path.is_file()


def test_collect_surfaces_gitea_actions_success_as_test_evidence(monkeypatch):
    repo = "layho/web-app-init-base-env"
    monkeypatch.setenv("APP_FORGE_PROVIDER", "gitea")
    monkeypatch.setenv("APP_FORGE_BASE_URL", "http://127.0.0.1:3000/api/v1")
    tree = "e" * 40
    actions = {"context": "delivery-ci/exact-candidate", "status": "success",
               "description": f"run=118 job=exact-candidate head={H} base={B} merge={M} tree={tree}",
               "creator": None, "created_at": "2026-12-08T10:26:00Z"}
    def github(method, path, data=None):
        if path.endswith("/branches/preview"):
            return {"commit": {"sha": B}}
        if path.endswith("/branches/main"):
            return {"commit": {"sha": B}}
        if "/pulls?" in path:
            return [{"number": 114, "title": "Notification centre", "state": "open",
                     "base": {"ref": "preview", "sha": B},
                     "head": {"sha": H, "repo": {"full_name": repo}},
                     "draft": False, "merged_at": None, "merge_commit_sha": None}]
        if path.endswith("/pulls/114"):
            return {"number": 114, "title": "Notification centre", "state": "open",
                    "base": {"ref": "preview", "sha": B},
                    "head": {"sha": H, "repo": {"full_name": repo}},
                    "draft": False, "merged_at": None, "merge_commit_sha": None,
                    "mergeable": True, "mergeable_state": "clean",
                    "user": {"login": "basepreview-agent"}, "body": ""}
        if "/compare/" in path:
            return {"total_commits": 1}
        if path.endswith("/statuses?per_page=100"):
            return [actions]
        raise AssertionError(path)
    rows = p.collect(github, repo, "preview")
    assert rows[0]["url"] == "http://127.0.0.1:3000/" + repo + "/pulls/114"
    assert rows[0]["test"]["state"] == "success"
    assert rows[0]["test"]["tested_merge"] == M
    assert rows[0]["test"]["phase"] == "passed"
    assert "progress" not in rows[0]["test"]
    diagnostic = rows[0]["test"]["receipt_diagnostic"]
    assert diagnostic["source"] == "gitea_exact_candidate"
    assert diagnostic["matches"] is True and diagnostic["reason"] is None
    assert rows[0]["head_status"]["state"] == "success"
    task = development_tasks.unified_tasks([], {"prs": rows})[0]
    assert task["test_state"] == "success"
    assert task["delivery_status"] == "测试通过 · 待合并"


def test_collect_keeps_delivered_success_when_receipt_base_advanced(monkeypatch):
    repo = "layho/web-app-init-base-env"
    latest = "d" * 40
    monkeypatch.setenv("APP_FORGE_PROVIDER", "gitea")
    monkeypatch.setenv("APP_FORGE_BASE_URL", "http://127.0.0.1:3000/api/v1")
    actions = {"context": "delivery-ci/exact-candidate", "status": "success",
               "description": f"run=118 job=exact-candidate head={H} base={B} merge={M} tree={'e' * 40}",
               "creator": None, "created_at": "2026-12-08T10:26:00Z"}
    def github(method, path, data=None):
        if path.endswith("/branches/preview"):
            return {"commit": {"sha": latest}}
        if path.endswith("/branches/main"):
            return {"commit": {"sha": latest}}
        if "/pulls?" in path:
            return [{"number": 114, "title": "Notification centre", "state": "open",
                     "base": {"ref": "preview", "sha": latest},
                     "head": {"sha": H, "repo": {"full_name": repo}},
                     "draft": False, "merged_at": None, "merge_commit_sha": None}]
        if path.endswith("/pulls/114"):
            return {"number": 114, "title": "Notification centre", "state": "open",
                    "base": {"ref": "preview", "sha": latest},
                    "head": {"sha": H, "repo": {"full_name": repo}},
                    "draft": False, "merged_at": None, "merge_commit_sha": None,
                    "mergeable": True, "mergeable_state": "clean",
                    "user": {"login": "basepreview-agent"}, "body": ""}
        if "/compare/" in path:
            return {"total_commits": 0, "status": "behind"}
        if path.endswith("/statuses?per_page=100"):
            return [actions]
        raise AssertionError(path)
    rows = p.collect(github, repo, "preview")
    assert rows[0]["delivered_preview"] is True
    assert rows[0]["test"]["state"] == "success"
    assert rows[0]["test"].get("delivery_evidence") is True
    diagnostic = rows[0]["test"]["receipt_diagnostic"]
    assert diagnostic["source"] == "gitea_exact_candidate"
    assert diagnostic["matches"] is False
    assert diagnostic["reason"] == "test_receipt_candidate_mismatch"
    assert rows[0]["test"]["previous_pass"]["reason"] == "base_changed"
    assert rows[0]["test"]["previous_pass"]["base"] == B
    task = development_tasks.unified_tasks([], {"prs": rows})[0]
    assert task["published_in_main"] is True
    assert task["delivery_status"] == "代码已正式发布 · 历史 PR 记录"
    assert task["test_state"] == "success"


def _actions(state, at, head=H, base=B, merge=M, ident=None):
    row = {"context": "delivery-ci/exact-candidate", "status": state,
           "description": f"run=339 job=exact-candidate head={head} base={base} merge={merge} tree={'e' * 40}",
           "creator": None, "created_at": at}
    if ident is not None:
        row["id"] = ident
    return row


def test_gitea_evidence_ignores_a_macci_receipt(monkeypatch):
    monkeypatch.setenv("APP_FORGE_PROVIDER", "gitea")
    monkeypatch.setenv("APP_FORGE_BASE_URL", "http://127.0.0.1:3000/api/v1")
    macci = status("success", "2026-12-10T01:00:00Z")
    macci["creator"] = {"login": "layho"}
    shown = p.evidence([macci], B)
    assert shown == {"state": "unknown"}
    assert "phase" not in shown
    assert p.historical_pass([macci], "d" * 40, "f" * 40, "layho") is None
    assert p.head_status_diagnostic([macci]) == {"state": "unknown", "at": None}
    failed = _actions("failure", "2026-12-10T02:00:00Z")
    failure = p.evidence([failed], B)
    assert failure["state"] == "failure" and failure["tested_merge"] == M
    assert "phase" not in failure


def test_gitea_numeric_status_id_beats_a_later_clock(monkeypatch):
    monkeypatch.setenv("APP_FORGE_PROVIDER", "gitea")
    monkeypatch.setenv("APP_FORGE_BASE_URL", "http://127.0.0.1:3000/api/v1")
    older_success = _actions("success", "2026-12-10T01:00:00Z", ident=9)
    newer_failure = _actions("failure", "2026-12-10T03:00:00Z", ident=2, merge="d" * 40)
    display = {**newer_failure, "id": 99, "context": "delivery-ci / exact-candidate (pull_request)"}
    shown = p.evidence([newer_failure, display, older_success], B)
    assert shown["state"] == "success" and shown["tested_merge"] == M
    diagnostic = p.receipt_diagnostic([newer_failure, display, older_success], B, M, "layho")
    assert diagnostic["matches"] is True and diagnostic["reason"] is None


def test_gitea_collect_uses_the_actions_quadruple_not_merge_commit_sha(monkeypatch):
    from app import feedback_delivery
    repo = "layho/web-app-init-base-env"
    monkeypatch.setenv("APP_FORGE_PROVIDER", "gitea")
    monkeypatch.setenv("APP_FORGE_BASE_URL", "http://127.0.0.1:3000/api/v1")
    macci_merge = "d" * 40
    macci = status("success", "2026-12-10T03:00:00Z", merge=macci_merge)
    macci["creator"] = {"login": "layho"}
    actions = _actions("success", "2026-12-10T01:00:00Z", ident=4)

    def github(method, path, data=None):
        if path.endswith("/branches/preview") or path.endswith("/branches/main"):
            return {"commit": {"sha": B}}
        if "/pulls?" in path:
            return [{"number": 183, "title": "receipt", "state": "open",
                     "base": {"ref": "preview", "sha": B},
                     "head": {"sha": H, "repo": {"full_name": repo}},
                     "draft": False, "merged_at": None, "merge_commit_sha": None}]
        if path.endswith("/pulls/183"):
            return {"number": 183, "title": "receipt", "state": "open",
                    "base": {"ref": "preview", "sha": B},
                    "head": {"sha": H, "repo": {"full_name": repo}},
                    "draft": False, "merged_at": None, "merge_commit_sha": None,
                    "mergeable": True, "user": {"login": "layho"}, "body": "Refs #5"}
        if "/compare/" in path:
            return {"total_commits": 1}
        if path.endswith("/statuses?per_page=100"):
            return [macci, actions]
        raise AssertionError(path)

    rows = p.collect(github, repo, "preview")
    assert rows[0]["test"]["tested_merge"] == M
    assert rows[0]["test"]["state"] == "success"
    assert rows[0]["test"]["receipt_diagnostic"]["matches"] is True
    assert "progress" not in rows[0]["test"]
    assert macci_merge not in str(rows[0]["test"])
    view = feedback_delivery.timeline(
        {"github_issue_number": 5, "developer_pr": 183, "delivered_sha": H,
         "created_at": "2026-12-10T00:00:00+00:00"},
        rows)
    tests = next(step for step in view["steps"] if step["key"] == "tests")
    assert tests["state"] == "complete"


def test_gitea_collect_does_not_promote_a_macci_only_status(monkeypatch):
    from app import feedback_delivery
    repo = "layho/web-app-init-base-env"
    monkeypatch.setenv("APP_FORGE_PROVIDER", "gitea")
    monkeypatch.setenv("APP_FORGE_BASE_URL", "http://127.0.0.1:3000/api/v1")
    macci = status("success", "2026-12-10T03:00:00Z")
    macci["creator"] = {"login": "layho"}

    def github(method, path, data=None):
        if path.endswith("/branches/preview") or path.endswith("/branches/main"):
            return {"commit": {"sha": B}}
        if "/pulls?" in path:
            return [{"number": 183, "state": "open", "base": {"ref": "preview", "sha": B},
                     "head": {"sha": H, "repo": {"full_name": repo}},
                     "draft": False, "merged_at": None, "merge_commit_sha": None}]
        if path.endswith("/pulls/183"):
            return {"number": 183, "title": "macci leftover", "state": "open",
                    "base": {"ref": "preview", "sha": B},
                    "head": {"sha": H, "repo": {"full_name": repo}},
                    "draft": False, "merged_at": None, "merge_commit_sha": None,
                    "mergeable": False, "user": {"login": "layho"}, "body": ""}
        if "/compare/" in path:
            return {"total_commits": 1}
        if path.endswith("/statuses?per_page=100"):
            return [macci]
        if path.endswith("/files?per_page=100"):
            return []
        raise AssertionError(path)

    rows = p.collect(github, repo, "preview")
    assert rows[0]["test"]["state"] == "unknown"
    assert "tested_merge" not in rows[0]["test"]
    assert rows[0]["test"]["receipt_diagnostic"]["reason"] == "test_receipt_missing"
    assert rows[0]["test"]["receipt_diagnostic"]["source"] == "gitea_exact_candidate"
    assert rows[0]["head_status"]["state"] == "unknown"
    assert rows[0]["conflict"]["reason"] == "目标分支存在合并冲突"
    view = feedback_delivery.timeline(
        {"github_issue_number": 5, "developer_pr": 183, "delivered_sha": H,
         "created_at": "2026-12-10T00:00:00+00:00"}, rows)
    tests = next(step for step in view["steps"] if step["key"] == "tests")
    assert tests["state"] != "complete"


def _closed_merge(repo, statuses):
    def github(method, path, data=None):
        if path.endswith("/branches/preview") or path.endswith("/branches/main"):
            return {"commit": {"sha": B}}
        if "/pulls?" in path:
            return [{"number": 35, "title": "测试", "state": "closed",
                     "base": {"ref": "preview", "sha": B, "repo": {"full_name": repo}},
                     "head": {"sha": H, "ref": "agent/test", "repo": {"full_name": repo}},
                     "draft": False, "merged_at": "2026-12-20T02:00:00+08:00",
                     "merge_commit_sha": M, "updated_at": "2026-12-20T02:00:00+08:00",
                     "user": {"login": "layho"}, "body": ""}]
        if path.endswith("/git/commits/" + M):
            return {"sha": M, "parents": [{"sha": B}, {"sha": H}]}
        if path.endswith("/statuses?per_page=100"):
            return statuses
        raise AssertionError(path)
    return github


def test_merged_head_owns_its_exact_candidate(monkeypatch):
    from app import feedback_delivery
    repo = "layho/web-app-init-base-env"
    monkeypatch.setenv("APP_FORGE_PROVIDER", "gitea")
    monkeypatch.setenv("APP_FORGE_BASE_URL", "http://127.0.0.1:3000/api/v1")
    own = _actions("success", "2026-12-20T01:00:00Z", ident=7)
    rows = p.collect(_closed_merge(repo, [own]), repo, "preview")
    assert rows[0]["merge_state"] == "merged"
    assert rows[0]["test"]["state"] == "success"
    assert rows[0]["test"]["delivery_evidence"] is True
    assert "receipt_diagnostic" not in rows[0]["test"]
    feedback = {"github_issue_number": 34, "developer_pr": 35, "delivered_sha": "9" * 40,
                "created_at": "2026-12-20T00:00:00+00:00"}
    mismatched = feedback_delivery.timeline(feedback, rows)
    assert mismatched["submission_diagnostic"] == "head_mismatch"
    rows[0]["contains_receipt_heads"] = ["9" * 40]
    linked = feedback_delivery.timeline(feedback, rows)
    assert linked["submission_diagnostic"] == "verified"
    assert linked["evidence"]["head_sha"] == H


def test_merged_pr_does_not_adopt_another_heads_success(monkeypatch):
    repo = "layho/web-app-init-base-env"
    monkeypatch.setenv("APP_FORGE_PROVIDER", "gitea")
    monkeypatch.setenv("APP_FORGE_BASE_URL", "http://127.0.0.1:3000/api/v1")
    other = _actions("success", "2026-12-20T03:00:00Z", head="f" * 40, ident=9)
    own = _actions("success", "2026-12-20T01:00:00Z", ident=4)
    rows = p.collect(_closed_merge(repo, [other, own]), repo, "preview")
    assert rows[0]["test"]["state"] == "success"
    assert rows[0]["test"].get("delivery_evidence") is not True


def test_merged_pr_does_not_revive_an_older_success(monkeypatch):
    repo = "layho/web-app-init-base-env"
    monkeypatch.setenv("APP_FORGE_PROVIDER", "gitea")
    monkeypatch.setenv("APP_FORGE_BASE_URL", "http://127.0.0.1:3000/api/v1")
    newer_failure = _actions("failure", "2026-12-20T03:00:00Z", base="c" * 40, ident=9)
    older_success = _actions("success", "2026-12-20T01:00:00Z", ident=4)
    rows = p.collect(_closed_merge(repo, [newer_failure, older_success]), repo, "preview")
    assert rows[0]["test"]["state"] != "success"
    assert rows[0]["test"].get("delivery_evidence") is not True
    other = _actions("success", "2026-12-20T04:00:00Z", head="f" * 40, base="c" * 40, ident=11)
    borrowed = p.collect(_closed_merge(repo, [other, older_success]), repo, "preview")
    assert borrowed[0]["test"]["state"] != "success"
    assert borrowed[0]["test"].get("delivery_evidence") is not True


def test_merged_success_cache_refetches_until_the_stamp(monkeypatch):
    repo = "layho/web-app-init-base-env"
    monkeypatch.setenv("APP_FORGE_PROVIDER", "gitea")
    monkeypatch.setenv("APP_FORGE_BASE_URL", "http://127.0.0.1:3000/api/v1")
    calls = {"statuses": 0}
    upstream = _closed_merge(repo, [_actions("success", "2026-12-20T01:00:00Z", ident=7)])

    def github(method, path, data=None):
        if path.endswith("/statuses?per_page=100"):
            calls["statuses"] += 1
        return upstream(method, path, data)

    first = p.collect(github, repo, "preview")
    assert first[0]["test"]["delivery_evidence"] is True
    stale = {35: {**first[0], "test": {"state": "success", "phase": "passed"}}}
    calls["statuses"] = 0
    again = p.collect(github, repo, "preview", cached=stale)
    assert calls["statuses"] == 1
    assert again[0]["test"]["delivery_evidence"] is True
    calls["statuses"] = 0
    held = p.collect(github, repo, "preview", cached={35: again[0]})
    assert calls["statuses"] == 0
    assert held[0]["test"]["delivery_evidence"] is True


def test_project_snapshot_marks_a_merged_preview_tip(tmp_path, monkeypatch):
    import json
    meta = tmp_path / ".app-init.json"
    meta.write_text(json.dumps({"repository": "layho/xz-ti-hunter", "domain": "hunter.layho.com"}))
    monkeypatch.setattr(p, "METADATA", meta)
    monkeypatch.delenv("APP_BASE_PREVIEW", raising=False)
    monkeypatch.setenv("APP_PUBLIC_ORIGIN", "https://hunter.layho.com")
    monkeypatch.setattr(p.operations, "deployment_events", lambda _path: [])
    data = {"synced_at": "2026-12-20T02:00:00+00:00", "repository": "layho/xz-ti-hunter",
            "branch": "main", "preview_sha": M, "published_main_sha": None,
            "prs": [{"number": 35, "merge_state": "merged", "merge_sha": M, "head": H,
                     "delivered_preview": False, "published_in_main": False,
                     "test": {"state": "success", "delivery_evidence": True}}]}
    out = p.project_snapshot(data, running_sha=B)
    assert out["prs"][0]["delivered_preview"] is True
    data["prs"][0]["delivered_preview"] = False
    data["prs"][0]["merge_sha"] = "d" * 40
    data["preview_sha"] = "e" * 40
    monkeypatch.setattr("app.release_acceptance.contains", lambda ancestor, descendant: ancestor == descendant)
    out = p.project_snapshot(data, running_sha=B)
    assert out["prs"][0]["delivered_preview"] is not True


def test_legacy_deployment_reader_keeps_an_update_behind_heartbeats(tmp_path):
    log = tmp_path / "operations.tsv"
    sha = "a" * 40
    lines = ["2026-12-19T04:23:36+00:00\tupdate_ok\t" + sha]
    lines.extend("2026-12-20T00:00:00+00:00\tupdate_no_change\t" + sha for _ in range(120))
    log.write_text("\n".join(lines) + "\n", encoding="utf-8")
    rows = p._legacy_deployment_events(log)
    assert rows[0]["code"] == "update_ok"
    assert rows[0]["sha"] == sha
    assert all(row["code"] != "update_no_change" for row in rows)


def test_missing_preview_checkout_is_not_a_deploy_failure(tmp_path):
    plain = tmp_path / "web-app-init-base-env"
    plain.mkdir()
    assert p.preview_station_absent(plain) is False
    main = tmp_path / "layho--app"
    main.mkdir()
    (main / ".app-init.json").write_text("{}\n", encoding="utf-8")
    assert p.preview_station_absent(main) is True
    preview = tmp_path / "layho--app-preview"
    preview.mkdir()
    (preview / ".app-init.json").write_text("{}\n", encoding="utf-8")
    assert p.preview_station_absent(main) is False
    assert p.preview_station_absent(preview) is False


def test_preview_note_attaches_without_enabling_acceptance():
    import base64
    import json
    note = json.dumps([{"version": "0.1.1", "title": "测试"}]).encode()
    payload = {"encoding": "base64", "content": base64.b64encode(note).decode(), "size": len(note),
               "download_url": "http://127.0.0.1/secret"}
    assert p.release_note_from_contents([payload]) is None
    parsed = p.release_note_from_contents(payload)
    assert parsed == {"version": "0.1.1", "title": "测试"}
    projection = {"acceptance": {"enabled": False, "state": "unavailable", "ready": False},
                  "versions_by_sha": {}, "candidate_updates": {}, "releases": [{"version": "0.1.0"}]}
    p.attach_preview_release(projection, M, lambda _sha: parsed, "7" * 40)
    assert projection["acceptance"]["enabled"] is False
    assert projection["acceptance"]["ready"] is False
    assert projection["acceptance"].get("decision") is None
    assert projection["acceptance"]["main_sha"] == "7" * 40
    assert projection["acceptance"]["preview_sha"] == M
    assert projection["versions_by_sha"][M] == "0.1.1"
    assert projection["candidate_updates"][M]["title"] == "测试"
    assert projection["releases"] == [{"version": "0.1.0"}]
    enabled = {"acceptance": {"enabled": True, "preview_sha": None}}
    p.attach_preview_release(enabled, M, lambda _sha: parsed)
    assert enabled["acceptance"].get("preview_sha") is None
