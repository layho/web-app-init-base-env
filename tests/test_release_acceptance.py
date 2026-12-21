"""Release acceptance must authorize exactly a tested candidate; no live Github calls."""
import json
import os
import pytest
from app import release_acceptance as acceptance

HEAD = "a" * 40
BASE = "b" * 40
MERGE = "c" * 40
RUNNING = "d" * 40
MAIN = "e" * 40
TREE = "f" * 40


def _release_projection(main):
    releases = json.loads(main.RELEASE_NOTES.read_text(encoding="utf-8"))
    deployments = main.operations.recent_operations(main.operations.OPERATIONS_LOG, deployments_only=True)
    return main.build_release_notes_projection(
        RUNNING, releases, deployments, main.pr_tracking.read_snapshot())


@pytest.fixture
def github(monkeypatch, tmp_path):
    from app import pr_tracking
    monkeypatch.setattr(pr_tracking, "CACHE", tmp_path / "pr-tracking.json")
    monkeypatch.setattr(acceptance, "RECEIPTS", tmp_path / "receipts")
    monkeypatch.setattr(acceptance, "ANCESTRY_CACHE", tmp_path / "ancestry-cache.json")
    monkeypatch.setenv("APP_BASE_PREVIEW", "1")
    monkeypatch.setenv("APP_PUBLIC_ORIGIN", "https://base.layho.com")
    monkeypatch.setenv("APP_GITHUB_FEEDBACK_TOKEN", "test-only")
    monkeypatch.setenv("APP_RUNNING_SHA", RUNNING)
    refs = {"main": MAIN, "preview": RUNNING}
    statuses = [{"context": acceptance.CONTEXT, "state": "success", "creator": {"login": acceptance.OWNER},
                 "description": f"base={BASE} merge={MERGE} passed"}]
    issues = []
    commits = {s: {"parents": [{"sha": BASE}, {"sha": HEAD}], "tree": {"sha": TREE}}
               for s in [RUNNING, MERGE]}
    def api(path, data=None, **kwargs):
        if path.startswith("/branches/"):
            return {"commit": {"sha": refs[path.split("/")[-1]]}}
        if path.startswith("/compare/"):
            left, right = path.split("/")[-1].split("...")
            return {"status": "ahead" if (left, right) == (MAIN, RUNNING) else "behind"}
        if path.startswith("/git/commits/"):
            return commits[path.split("/")[-1]]
        if path == f"/commits/{HEAD}/statuses?per_page=100":
            return statuses
        if path == f"/commits/{RUNNING}/pulls?per_page=100":
            return []  # Optional PR metadata; deliberately no associated PR.

        if path.startswith("/issues?"):
            return issues
        if path == "/issues":
            issue = {**data, "number": 91, "author_association": "OWNER", "state": "open"}
            issues.append(issue)
            return issue
        if path == "/issues/91":
            return issues[0]
        raise AssertionError(path)
    monkeypatch.setattr(acceptance, "api", api)
    return refs, statuses, issues, commits


def test_acceptance_records_tested_exact_version_once(github):
    refs, statuses, issues, commits = github
    statuses.append({**statuses[0], "state": "pending"})
    assert acceptance.submit(RUNNING, "0.1.2", True)["state"] == "queued"
    assert len(issues) == 1
    payload = json.loads(issues[0]["body"].split(" ", 1)[1])
    assert payload == {"schema": 1, "candidate_sha": RUNNING, "expected_main_sha": MAIN,
                       "version": "0.1.2", "test_head": HEAD, "test_base": BASE,
                       "tested_merge": MERGE, "tree": TREE,
                       "features": [], "features_unavailable": True}
    assert acceptance.submit(RUNNING, "0.1.2", True)["issue"] == 91
    assert len(issues) == 1
    refs["main"] = RUNNING
    assert acceptance.state(RUNNING)["state"] == "published"


def test_local_submission_projection_survives_web_restart_and_stays_sha_bound(github):
    acceptance.submit(RUNNING, "0.1.2", True)
    after_restart = acceptance.local_submission(RUNNING)
    assert after_restart == {
        "decision": "accepted", "state": "queued", "issue": 91,
        "accepted_at": acceptance.load_receipt(RUNNING)["at"],
        "authorization_recorded": True,
    }
    assert acceptance.local_submission("f" * 40) is None

    github[0]["main"] = RUNNING
    acceptance.save_receipt(RUNNING, {**acceptance.load_receipt(RUNNING), "issue": None})
    assert acceptance.local_submission(RUNNING)["state"] == "published"
    assert acceptance.local_submission(RUNNING)["decision"] == "accepted"


def test_duplicate_acceptance_submit_keeps_durable_success_when_forge_is_temporarily_unavailable(github, monkeypatch):
    acceptance.submit(RUNNING, "0.1.2", True)
    monkeypatch.setattr(acceptance, "api", lambda *_args, **_kwargs: (_ for _ in ()).throw(
        acceptance.AcceptanceError("upstream unavailable")))

    result = acceptance.submit(RUNNING, "0.1.2", True)

    assert result == {"enabled": True, "state": "queued", "issue": 91,
                      "authorization_recorded": True}


def test_accept_endpoint_persists_exact_sha_before_refresh(github, monkeypatch, tmp_path):
    from types import SimpleNamespace
    from fastapi import Response
    from app import main
    from scripts import sync_development_tasks

    # Generated applications keep protected 0.1.0 notes with no acceptance flag.
    # The endpoint must see a notes file that actually requires acceptance.
    notes = tmp_path / "release_notes.json"
    notes.write_text(json.dumps([{"version": main.app.version, "acceptance_required": True}]), encoding="utf-8")
    monkeypatch.setattr(main, "RELEASE_NOTES", notes)
    monkeypatch.setattr(main.auth, "authorize_session", lambda *_args: None)
    monkeypatch.setattr(main.operations, "recent_operations", lambda *_args, **_kwargs: [
        {"code": "update_ok", "sha": RUNNING}])
    monkeypatch.setattr(main, "deployment_block_reason", lambda _sha: "")
    monkeypatch.setattr(sync_development_tasks, "enqueue_refresh", lambda **_kwargs: {
        "state": "queued", "task_id": "refresh-1"})
    request = SimpleNamespace(headers={"origin": "https://base.layho.com"})

    result = main.accept_release(
        main.ReleaseAcceptanceIn(sha=RUNNING, version=main.app.version),
        request, Response(), None)

    assert result["state"] == "queued"
    assert result["projection_refresh"]["state"] == "queued"
    assert acceptance.load_receipt(RUNNING)["decision"] == "accepted"
    assert acceptance.local_submission(RUNNING)["authorization_recorded"] is True
    assert len(github[2]) == 1


def test_accept_endpoint_rejects_matching_version_without_acceptance(github, monkeypatch, tmp_path):
    from types import SimpleNamespace
    from fastapi import HTTPException, Response
    from app import main

    notes = tmp_path / "release_notes.json"
    notes.write_text(json.dumps([{"version": main.app.version, "title": "应用初始化"}]), encoding="utf-8")
    monkeypatch.setattr(main, "RELEASE_NOTES", notes)
    monkeypatch.setattr(main.auth, "authorize_session", lambda *_args: None)
    request = SimpleNamespace(headers={"origin": "https://base.layho.com"})
    with pytest.raises(HTTPException) as error:
        main.accept_release(
            main.ReleaseAcceptanceIn(sha=RUNNING, version=main.app.version),
            request, Response(), None)
    assert error.value.status_code == 409
    assert error.value.detail == "当前版本不匹配或无需验收"
    assert not github[2]


@pytest.mark.parametrize(("creator", "reason"), [(None, "缺少创建者身份"), ({"login": "other"}, "创建者不可信")])
def test_acceptance_rejects_latest_status_with_invalid_creator(github, creator, reason):
    _, statuses, issues, _ = github
    statuses.insert(0, {**statuses[0], "creator": creator})
    with pytest.raises(acceptance.AcceptanceError, match=reason):
        acceptance.submit(RUNNING, "0.1.2", True)
    assert issues == []
    assert acceptance.load_receipt(RUNNING) is None


@pytest.mark.parametrize("failure", ["not_deployed", "stale_runtime", "new_preview", "failed_test", "wrong_tree", "wrong_base"])
def test_release_preconditions_fail_closed(github, failure):
    refs, statuses, issues, commits = github
    sha, deployed = RUNNING, True
    if failure == "not_deployed":
        deployed = False
    elif failure == "stale_runtime":
        sha = HEAD
    elif failure == "new_preview":
        refs["preview"] = HEAD
    elif failure == "failed_test":
        statuses[0]["state"] = "failure"
    elif failure == "wrong_tree":
        commits[MERGE]["tree"]["sha"] = HEAD
    elif failure == "wrong_base":
        statuses[0]["description"] = f"base={HEAD} merge={MERGE} passed"
    with pytest.raises(acceptance.AcceptanceError):
        acceptance.submit(sha, "0.1.2", deployed)
    assert not issues


def test_normal_app_cannot_publish(github, monkeypatch):
    monkeypatch.delenv("APP_BASE_PREVIEW")
    assert acceptance.state(RUNNING)["enabled"] is False
    with pytest.raises(acceptance.AcceptanceError):
        acceptance.submit(RUNNING, "0.1.2", True)
    assert not github[2]


def test_derived_preview_station_can_accept_and_main_cannot(github, monkeypatch):
    monkeypatch.delenv("APP_BASE_PREVIEW", raising=False)
    monkeypatch.setenv("TRACK_BRANCH", "main")
    monkeypatch.setenv("APP_PUBLIC_ORIGIN", "https://hunter.layho.com")
    monkeypatch.setenv("APP_INIT_PORT", "20865")
    monkeypatch.setenv("APP_FORGE_TOKEN", "test-only")
    assert acceptance.enabled() is False
    monkeypatch.setenv("TRACK_BRANCH", "preview")
    monkeypatch.setenv("APP_PUBLIC_ORIGIN", "https://pre-hunter.layho.com")
    assert acceptance.enabled() is True
    monkeypatch.setenv("APP_BASE_PREVIEW", "1")
    assert acceptance.enabled() is False
    monkeypatch.delenv("APP_BASE_PREVIEW")
    monkeypatch.setenv("APP_PUBLIC_ORIGIN", "https://hunter.layho.com")
    assert acceptance.enabled() is False


def test_lost_local_receipt_reuses_owner_issue(github):
    acceptance.submit(RUNNING, "0.1.2", True)
    acceptance.receipt_path(RUNNING).unlink()
    result = acceptance.submit(RUNNING, "0.1.2", True)
    assert result["issue"] == 91
    assert len(github[2]) == 1


def test_acceptance_readiness_blocks_newer_preview(github):
    refs, _, _, _ = github
    deployments = [{"code": "update_ok", "sha": RUNNING}]
    assert acceptance.acceptance_readiness(RUNNING, "0.1.17", "0.1.17", deployments)["ready"]
    refs["preview"] = HEAD
    gate = acceptance.acceptance_readiness(RUNNING, "0.1.17", "0.1.17", deployments)
    assert not gate["ready"]
    assert gate["preview_sha"] == HEAD


def test_acceptance_readiness_requires_successful_matching_deploy(github):
    assert not acceptance.acceptance_readiness(RUNNING, "0.1.18", "0.1.18", [])["ready"]
    assert not acceptance.acceptance_readiness(RUNNING, "0.1.18", "0.1.18", [
        {"code": "update_failed", "sha": RUNNING}
    ])["ready"]
    assert not acceptance.acceptance_readiness(RUNNING, "0.1.17", "0.1.18", [
        {"code": "update_ok", "sha": RUNNING}
    ])["ready"]


def test_acceptance_readiness_fails_closed_when_github_unreachable(github, monkeypatch):
    monkeypatch.setattr(acceptance, "ref", lambda name: (_ for _ in ()).throw(acceptance.AcceptanceError("offline")))
    gate = acceptance.acceptance_readiness(RUNNING, "0.1.18", "0.1.18", [
        {"code": "update_ok", "sha": RUNNING}
    ])
    assert not gate["ready"]


def test_release_page_reports_new_preview_after_previous_sha_was_published(github, monkeypatch):
    from fastapi import Response
    from app import main

    refs, _, _, _ = github
    refs.update(main=RUNNING, preview=HEAD)
    monkeypatch.setattr(acceptance, "load_receipt", lambda sha: {"issue": 55})
    monkeypatch.setattr(main.operations, "recent_operations", lambda *a, **kw: [
        {"code": "update_ok", "sha": RUNNING}])
    monkeypatch.setattr(main, "deployment_block_reason", lambda sha: "")
    gate = _release_projection(main)["acceptance"]
    assert gate["state"] == "published"
    assert gate["preview_sha"] == HEAD
    assert not gate["ready"]
    assert "旧版" in gate["reason"]


def test_active_deployment_overrides_previous_success(github, monkeypatch, tmp_path):
    from fastapi import HTTPException, Response
    from unittest.mock import Mock
    from app import main

    log = tmp_path / "logs" / "operations.tsv"
    log.parent.mkdir()
    log.write_text(f"2026-11-22T13:16:03Z\tupdate_ok\t{RUNNING}\n")
    monkeypatch.setattr(main.operations, "OPERATIONS_LOG", log)
    (tmp_path / ".webapp-deploy.lock").mkdir()
    gate = _release_projection(main)["acceptance"]
    assert not gate["ready"]
    assert "部署请求尚未完成" in gate["reason"]
    monkeypatch.setattr(main.auth, "authorize_session", lambda *args: None)
    request = Mock(headers={"origin": "https://base.layho.com"})
    with pytest.raises(HTTPException) as error:
        main.accept_release(main.ReleaseAcceptanceIn(sha=RUNNING, version=main.app.version),
                            request, Response(), None)
    assert error.value.status_code == 409
    assert not github[2]


def test_published_without_receipt_reports_main_without_claiming_acceptance(github):
    refs, _, issues, _ = github
    refs["main"] = RUNNING
    result = acceptance.state(RUNNING)
    assert result == {"enabled": True, "state": "not_requested", "main_sha": RUNNING, "is_published": True}
    assert acceptance.load_receipt(RUNNING) is None
    assert acceptance.submit(RUNNING, "0.2.0", True)["state"] == "published"
    assert acceptance.load_receipt(RUNNING)["decision"] == "accepted"
    assert not issues


def test_unpublished_without_receipt_reports_main(github):
    result = acceptance.state(RUNNING)
    assert result["main_sha"] == MAIN
    assert result["is_published"] is False
    assert result["state"] == "not_requested"


def test_github_http_error_distinguishes_rate_limit_and_permission():
    from io import BytesIO
    from urllib.error import HTTPError
    def error(code, headers, body):
        return HTTPError("https://api.github.com/test", code, "test", headers, BytesIO(json.dumps(body).encode()))
    assert "主额度耗尽" in acceptance.github_http_error(error(403, {"X-RateLimit-Remaining":"0"}, {}))
    assert "请求限流" in acceptance.github_http_error(error(403, {"Retry-After":"60"}, {}))
    assert "请求限流" in acceptance.github_http_error(error(403, {}, {"message":"secondary rate limit secret"}))
    msg = acceptance.github_http_error(error(403, {}, {"message":"secret credential"}))
    assert "接口权限" in msg and "secret" not in msg
    assert "身份认证失败" in acceptance.github_http_error(error(401, {}, {}))


@pytest.mark.parametrize("code", [500, 502, 503, 504])
def test_github_read_recovers_transient_server_error(monkeypatch, code):
    from io import BytesIO
    from urllib.error import HTTPError
    monkeypatch.setattr(acceptance, "github_token", lambda: "test-only")
    calls, sleeps = [], []
    class Opener:
        def open(self, request, timeout):
            calls.append(request.get_method())
            if len(calls) < 3:
                raise HTTPError(request.full_url, code, "test", {}, BytesIO(b"private"))
            return BytesIO(b'{"ok": true}')
    monkeypatch.setattr(acceptance, "build_opener", lambda *a: Opener())
    monkeypatch.setattr(acceptance.time, "sleep", sleeps.append)
    assert acceptance.github("/repos/owner/repo/pulls") == {"ok": True}
    assert calls == ["GET", "GET", "GET"]
    assert sleeps == [0.5, 1.0]


@pytest.mark.parametrize("code, data, expected", [
    (500, None, 3), (500, {"title": "test"}, 1),
    (401, None, 1), (403, None, 1), (429, None, 1), (404, None, 1),
])
def test_github_retry_is_bounded_and_never_replays_writes(monkeypatch, code, data, expected):
    from io import BytesIO
    from urllib.error import HTTPError
    monkeypatch.setattr(acceptance, "github_token", lambda: "test-only")
    calls, sleeps = [], []
    class Opener:
        def open(self, request, timeout):
            calls.append(request.get_method())
            raise HTTPError(request.full_url, code, "test", {}, BytesIO(b"private"))
    monkeypatch.setattr(acceptance, "build_opener", lambda *a: Opener())
    monkeypatch.setattr(acceptance.time, "sleep", sleeps.append)
    with pytest.raises(acceptance.AcceptanceError) as exc:
        acceptance.github("/repos/owner/repo/issues", data)
    assert str(exc.value).startswith(f"GH-REST-{code}")
    assert "private" not in str(exc.value)
    assert len(calls) == expected
    assert len(sleeps) == expected - 1
    if expected == 3:
        assert "已尝试 3 次" in str(exc.value)


@pytest.mark.parametrize("failure", ["network", "invalid_json"])
@pytest.mark.parametrize("data", [None, {"mutation": "example"}])
def test_transport_retry_is_bounded_and_never_replays_post(monkeypatch, failure, data):
    from io import BytesIO
    from urllib.error import URLError
    calls, sleeps = [], []
    monkeypatch.setattr(acceptance, "github_token", lambda: "test-only")
    class Opener:
        def open(self, request, timeout):
            calls.append(request)
            if len(calls) == 1:
                if failure == "network":
                    raise URLError("private transport detail")
                return BytesIO(b"not-json")
            return BytesIO(b'{"ok":true}')
    monkeypatch.setattr(acceptance, "build_opener", lambda *a: Opener())
    monkeypatch.setattr(acceptance.time, "sleep", sleeps.append)
    if data is None:
        assert acceptance.github("/repos/owner/repo/issues") == {"ok": True}
        assert len(calls) == 2 and sleeps == [0.5]
    else:
        expected = "GH-REST-DATA" if failure == "invalid_json" else "GH-REST-NETWORK"
        with pytest.raises(acceptance.AcceptanceError, match=expected) as error:
            acceptance.github("/repos/owner/repo/issues", data)
        assert "private transport detail" not in str(error.value)
        assert "not-json" not in str(error.value)
        assert len(calls) == 1 and sleeps == []


def test_unsafe_system_bundle_stays_a_tls_error(monkeypatch):
    import ssl
    from app import github_budget

    class Empty:
        verify_mode = ssl.CERT_REQUIRED
        check_hostname = True

        def cert_store_stats(self):
            return {"x509_ca": 0}

        def load_verify_locations(self, cafile):
            raise AssertionError(cafile)

    monkeypatch.setattr(github_budget.ssl, "create_default_context", lambda: Empty())

    def missing(*args, **kwargs):
        raise FileNotFoundError(args[0] if args else "")

    monkeypatch.setattr(github_budget.os, "open", missing)
    with pytest.raises(github_budget.TrustStoreUnavailable):
        github_budget.trusted_https_context()
    message = github_budget.describe_transport_failure(github_budget.TrustStoreUnavailable("secret path"))
    assert message.startswith("GH-REST-TLS") and "secret" not in message


def test_tls_and_disconnect_are_distinct_and_a_later_read_recovers(monkeypatch):
    import errno
    import ssl
    from urllib.error import URLError
    from app import github_budget
    tls = github_budget.describe_transport_failure(URLError(ssl.SSLError("secret certificate path")))
    refused = github_budget.describe_transport_failure(URLError(OSError(errno.ECONNREFUSED, "secret address")))
    assert tls.startswith("GH-REST-TLS") and "secret" not in tls
    assert refused.startswith("GH-REST-NETWORK") and "ECONNREFUSED" in refused and "secret" not in refused
    context = github_budget.trusted_https_context()
    assert context.cert_store_stats()["x509_ca"] > 0
    assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname is True
    monkeypatch.setattr(acceptance, "github_token", lambda: "test-only")
    calls, sleeps = [], []

    class Opener:
        def open(self, request, timeout):
            calls.append(request.full_url)
            if len(calls) == 1:
                raise URLError(OSError(errno.ECONNREFUSED, "down"))
            return __import__("io").BytesIO(b'{"ok": true}')

    monkeypatch.setattr(acceptance, "build_opener", lambda *args: Opener())
    monkeypatch.setattr(acceptance.time, "sleep", sleeps.append)
    assert acceptance.github("/repos/owner/repo/issues") == {"ok": True}
    assert len(calls) == 2 and sleeps == [0.5]


def test_candidate_update_details_never_reuses_unrelated_pr(monkeypatch):
    from app import main, pr_tracking, release_acceptance
    sha, previous = "a"*40, "b"*40
    monkeypatch.setenv("APP_BASE_PREVIEW","1")
    monkeypatch.setattr(pr_tracking,"read_snapshot",lambda: {"prs":[
        {"number":259,"merge_state":"merged","merge_sha":sha,"title":"actual candidate","test":{"state":"success"}},
        {"number":258,"merge_state":"merged","merge_sha":previous,"title":"old candidate"},
    ]})
    monkeypatch.setattr(pr_tracking,"snapshot",lambda data=None: data or {})
    monkeypatch.setattr(release_acceptance,"enabled",lambda: True)
    def api(path):
        assert path == f"/commits/{sha}/pulls?per_page=100"
        return [
            {"number":258,"merge_commit_sha":previous,"merged_at":"2026-12-01","base":{"ref":"preview"},"title":"wrong","body":"wrong"},
            {"number":259,"merge_commit_sha":sha,"merged_at":"2026-12-01","base":{"ref":"preview"},"title":"actual candidate","body":"exact changes"},
        ]
    monkeypatch.setattr(release_acceptance,"api",api)
    result=main.candidate_update_details(sha)
    assert result[sha]["body"] == "exact changes"
    assert result[sha]["number"] == 259
    assert result[sha]["test_state"] == "success"
    assert result[previous]["title"] == "old candidate"
    monkeypatch.delenv("APP_BASE_PREVIEW")
    assert main.candidate_update_details(sha) == {}


def _foundation_station(monkeypatch):
    """Bind examples that name the foundation repository to that station.

    A derived installation keeps ``.app-init.json``. These examples are not
    that installation: an unverified checkout must not retarget their URLs.
    """
    monkeypatch.setenv("APP_BASE_PREVIEW", "1")
    monkeypatch.setenv("APP_PUBLIC_ORIGIN", "https://base.layho.com")
    monkeypatch.delenv("TRACK_BRANCH", raising=False)
    monkeypatch.delenv("APP_INIT_PORT", raising=False)
    monkeypatch.delenv("APP_FORGE_PROVIDER", raising=False)
    monkeypatch.delenv("APP_FORGE_BASE_URL", raising=False)


def test_gitea_update_record_uses_tested_merge_of_an_open_delivery(monkeypatch):
    from app import main, pr_tracking, release_acceptance
    sha, other = "a" * 40, "b" * 40
    _foundation_station(monkeypatch)
    monkeypatch.setenv("APP_FORGE_PROVIDER", "gitea")
    monkeypatch.setenv("APP_FORGE_BASE_URL", "http://127.0.0.1:3000/api/v1")
    monkeypatch.setattr(pr_tracking, "read_snapshot", lambda: {"prs": [
        {"number": 183, "merge_state": "open", "merge_sha": None, "delivered_preview": True,
         "title": "receipt judgment", "test": {"state": "success", "tested_merge": sha}},
        {"number": 170, "merge_state": "open", "delivered_preview": False,
         "title": "not this running sha", "test": {"state": "success", "tested_merge": other}},
    ]})
    monkeypatch.setattr(pr_tracking, "snapshot", lambda data=None: data or {})
    monkeypatch.setattr(release_acceptance, "enabled", lambda: True)
    calls = []

    def api(path):
        calls.append(path)
        assert path == "/pulls/183"
        return {"number": 183, "title": "receipt judgment", "body": "exact actions merge",
                "merge_commit_sha": None, "merged_at": None, "base": {"ref": "preview"}}

    monkeypatch.setattr(release_acceptance, "api", api)
    result = main.candidate_update_details(sha)
    assert calls == ["/pulls/183"]
    assert result[sha]["number"] == 183
    assert result[sha]["body"] == "exact actions merge"
    assert result[sha]["url"] == "http://127.0.0.1:3000/layho/web-app-init-base-env/pulls/183"
    assert other not in result
    assert "merge_commit_sha" not in str(calls)


def test_gitea_acceptance_readiness_requires_the_actions_receipt(monkeypatch):
    running = "d" * 40
    monkeypatch.setenv("APP_FORGE_PROVIDER", "gitea")
    monkeypatch.setenv("APP_FORGE_BASE_URL", "http://127.0.0.1:3000/api/v1")
    monkeypatch.setattr(acceptance, "enabled", lambda: True)
    monkeypatch.setattr(acceptance, "ref", lambda name: running)
    deployments = [{"code": "update_ok", "sha": running}]

    def missing(_sha):
        raise acceptance.AcceptanceError("当前候选尚无有效 Gitea Actions 精确候选成功回执")

    monkeypatch.setattr(acceptance, "test_evidence", missing)
    blocked = acceptance.acceptance_readiness(running, "0.8.8", "0.8.8", deployments)
    assert blocked["ready"] is False
    assert "Gitea Actions" in blocked["reason"]
    monkeypatch.setattr(acceptance, "test_evidence", lambda sha: {"tested_merge": sha})
    assert acceptance.acceptance_readiness(running, "0.8.8", "0.8.8", deployments)["ready"] is True


def test_missing_candidate_metadata_does_not_block_acceptance_page(github, monkeypatch):
    from fastapi import Response
    from app import main

    original = acceptance.api
    def api(path, data=None):
        if path == f"/commits/{RUNNING}/pulls?per_page=100":
            raise acceptance.AcceptanceError("optional metadata unavailable")
        return original(path, data)
    monkeypatch.setattr(acceptance, "api", api)
    monkeypatch.setattr(main.operations, "recent_operations", lambda *a, **kw: [
        {"code": "update_ok", "sha": RUNNING}])
    monkeypatch.setattr(main, "deployment_block_reason", lambda sha: "")
    result = _release_projection(main)
    assert result["candidate_updates"] == {}
    assert result["acceptance"]["state"] == "not_requested"
    # Missing publication proof keeps acceptance disabled even when optional
    # candidate-description metadata is unavailable.
    assert result["acceptance"]["ready"] is False
    assert result["acceptance"]["preview_sha"] == RUNNING


def test_superseded_acceptance_reopens_submission(monkeypatch, github):
    """A publisher-superseded baseline record allows one fresh authorization."""
    closed = {"number": 91, "author_association": "OWNER", "user": {"login": acceptance.OWNER},
              "state": "closed", "title": f"[BASE-ACCEPTANCE {RUNNING}]",
              "body": "[BASE_ACCEPTANCE] {\"schema\":0}"}
    comments = [{"author_association": "OWNER", "user": {"login": acceptance.OWNER},
                 "body": acceptance.SUPERSEDED_MARKER + json.dumps({"candidate_sha": RUNNING,
                                                                   "main_sha": MAIN}, sort_keys=True)}]
    issues = [closed]
    original = acceptance.api

    def api(path, data=None):
        if path == "/issues/91":
            return closed
        if path == "/issues/91/comments":
            return comments
        if path.startswith("/issues?"):
            return issues
        if path == "/issues":
            raise AssertionError("superseded flow must not create a second identical issue here")
        return original(path, data=data)

    monkeypatch.setattr(acceptance, "api", api)
    monkeypatch.setenv("APP_RUNNING_SHA", RUNNING)
    from datetime import datetime
    import os
    (acceptance.RECEIPTS).mkdir(parents=True, exist_ok=True)
    acceptance.save_receipt(RUNNING, {"issue": 91, "decision": "accepted",
                                      "at": datetime.now().isoformat(), "test_head": HEAD})
    assert acceptance.superseded(91) is True
    carried = acceptance.state(RUNNING)
    assert carried["state"] == "not_requested"
    assert carried["baseline_carried"] is True
    assert "issue" not in carried
    found = acceptance.find_issue(f"[BASE-ACCEPTANCE {RUNNING}]",
                                  "[BASE_ACCEPTANCE] " + json.dumps({"candidate_sha": RUNNING,
                                                                     "expected_main_sha": MAIN,
                                                                     "schema": 1, "version": "0.7.0",
                                                                     "test_head": HEAD, "test_base": BASE,
                                                                     "tested_merge": MERGE, "tree": TREE},
                                                                    sort_keys=True, separators=(",", ":")))
    assert found is None  # the closed owner issue is seen, then skipped because it was superseded
    comments.clear()
    with pytest.raises(acceptance.AcceptanceError, match="不同发布基线"):
        acceptance.find_issue(f"[BASE-ACCEPTANCE {RUNNING}]",
                              "[BASE_ACCEPTANCE] " + json.dumps({"candidate_sha": RUNNING,
                                                                 "expected_main_sha": MAIN,
                                                                 "schema": 1, "version": "0.7.0",
                                                                 "test_head": HEAD, "test_base": BASE,
                                                                 "tested_merge": MERGE, "tree": TREE},
                                                                sort_keys=True, separators=(",", ":")))


def test_silent_close_never_reopens_submission(monkeypatch, github):
    """A closed acceptance without the exact marker stays blocked."""
    closed = {"number": 91, "author_association": "OWNER", "user": {"login": acceptance.OWNER},
              "state": "closed", "title": f"[BASE-ACCEPTANCE {RUNNING}]"}
    original = acceptance.api

    def api(path, data=None):
        if path == "/issues/91":
            return closed
        if path == "/issues/91/comments":
            return []
        return original(path, data=data)

    monkeypatch.setattr(acceptance, "api", api)
    from datetime import datetime
    (acceptance.RECEIPTS).mkdir(parents=True, exist_ok=True)
    acceptance.save_receipt(RUNNING, {"issue": 91, "decision": "accepted",
                                      "at": datetime.now().isoformat(), "test_head": HEAD})
    assert acceptance.superseded(91) is False
    blocked = acceptance.state(RUNNING)
    assert blocked["state"] == "blocked"
    assert blocked.get("baseline_carried") is not True


def test_receipt_reader_acl_granted_only_for_declared_reader(tmp_path, monkeypatch, github):
    monkeypatch.setenv("APP_BASE_PREVIEW", "1")
    monkeypatch.setenv("APP_PUBLIC_ORIGIN", "https://base.layho.com")
    monkeypatch.setenv("APP_GITHUB_TOKEN", "test-token")
    runs = []
    monkeypatch.setattr(acceptance, "reader_acl_uid", lambda: 0)
    monkeypatch.setattr(acceptance.sys, "platform", "darwin")
    monkeypatch.setattr(acceptance.subprocess, "run",
                        lambda argv, **kw: runs.append(argv) or type("R", (), {"returncode": 0})())
    path = tmp_path / "receipt.json"
    monkeypatch.setattr(acceptance, "receipt_path", lambda sha: path)
    acceptance.RECEIPTS.mkdir(parents=True, exist_ok=True)
    acceptance.save_receipt("a" * 40, {"issue": 7})
    assert path.read_text()
    assert runs and any("allow read" in arg for arg in runs[0])


def test_receipt_reader_acl_skipped_without_target(tmp_path, monkeypatch, github):
    runs = []
    monkeypatch.setattr(acceptance, "reader_acl_uid", lambda: None)
    monkeypatch.setattr(acceptance.sys, "platform", "darwin")
    monkeypatch.setattr(acceptance.subprocess, "run",
                        lambda argv, **kw: runs.append(argv) or type("R", (), {"returncode": 0})())
    path = tmp_path / "receipt.json"
    monkeypatch.setattr(acceptance, "receipt_path", lambda sha: path)
    acceptance.RECEIPTS.mkdir(parents=True, exist_ok=True)
    acceptance.save_receipt("a" * 40, {"issue": 7})
    assert runs == []


def test_features_are_aggregated_by_pull_request_and_bounded(github, monkeypatch):
    acc = acceptance
    commits = [{"commit": {"message": "Merge pull request #101 from a/x\n\nbody"}} for _ in range(3)]
    commits += [{"commit": {"message": "Merge pull request #102 from a/y"}}]
    commits += [{"commit": {"message": "chore: direct commit (#103)"}}]
    monkeypatch.setattr(acc, "api", lambda path, *a, **k: {"commits": commits})
    result = acc.features("a" * 40, "b" * 40)
    numbers = [item["pr"] for item in result["features"]]
    assert numbers == [101, 102, 103]
    assert all(isinstance(item["title"], str) and len(item["title"]) <= 160 for item in result["features"])


def test_blank_subjects_do_not_hide_a_later_pull_request(monkeypatch):
    """A blank subject must not occupy a pull-request key or the 50-row cap."""
    _foundation_station(monkeypatch)
    commits = [{"sha": "1" * 40, "commit": {"message": "\n"}},
               {"sha": "2" * 40, "commit": {"message": "   "}},
               {"commit": {"message": "Fix the acceptance list (#445)"}}]

    def fake(path, *args, **kwargs):
        if path.startswith("/compare/"):
            return {"commits": commits}
        if path.endswith("/pulls?per_page=1"):
            return [{"number": 445}]
        raise AssertionError(path)

    monkeypatch.setattr(acceptance, "api", fake)
    assert acceptance.features("a" * 40, "b" * 40) == {
        "features": [{"pr": 445, "title": "Fix the acceptance list (#445)", "source": "github",
                      "url": "https://github.com/layho/web-app-init-base-env/pull/445"}]}


def test_features_failure_is_reported_not_fatal(monkeypatch):
    acc = acceptance

    def broken(*args, **kwargs):
        raise acc.AcceptanceError("unavailable")

    monkeypatch.setattr(acc, "api", broken)
    assert acc.features("a" * 40, "b" * 40) == {"features": [], "features_unavailable": True}


def test_release_notes_projects_existing_feature_aggregation(github, monkeypatch):
    """The page reuses features(); it does not invent a second aggregator."""
    from fastapi import Response
    from app import main

    original = acceptance.api
    calls = []

    def api(path, data=None, **kwargs):
        calls.append((path, kwargs.get("consumer", "delivery")))
        if path == f"/compare/{MAIN}...{RUNNING}":
            return {"status": "ahead", "commits": [
                {"sha": "1" * 40, "commit": {"message": "Merge pull request #445 from a/b\n\nbody"}},
                {"sha": "2" * 40, "commit": {"message": "[V0.8.0] coordinated"}},
                {"pr": True, "title": "not a commit"},
            ]}
        if path == f"/commits/{'2' * 40}/pulls?per_page=1":
            return [{"number": 447}]
        return original(path, data)

    monkeypatch.setattr(acceptance, "api", api)
    monkeypatch.setattr(main.operations, "recent_operations", lambda *args, **kwargs: [
        {"code": "update_ok", "sha": RUNNING}])
    monkeypatch.setattr(main, "deployment_block_reason", lambda sha: "")
    gate = _release_projection(main)["acceptance"]
    assert gate["ready"] is True
    assert gate["features_unavailable"] is False
    assert gate["features"] == [
        {"pr": 445, "title": "Merge pull request #445 from a/b", "source": "github",
         "url": "https://github.com/layho/web-app-init-base-env/pull/445"},
        {"pr": 447, "title": "[V0.8.0] coordinated", "source": "github",
         "url": "https://github.com/layho/web-app-init-base-env/pull/447"},
    ]
    assert (f"/compare/{MAIN}...{RUNNING}", "core") in calls
    assert all(consumer == "core" for path, consumer in calls if path.endswith("/pulls?per_page=1"))


def test_release_notes_feature_failure_disables_acceptance(github, monkeypatch):
    from fastapi import Response
    from app import main

    original = acceptance.api

    def api(path, data=None, **kwargs):
        if path == f"/compare/{MAIN}...{RUNNING}":
            raise acceptance.AcceptanceError("compare unavailable")
        return original(path, data)

    monkeypatch.setattr(acceptance, "api", api)
    monkeypatch.setattr(main.operations, "recent_operations", lambda *args, **kwargs: [
        {"code": "update_ok", "sha": RUNNING}])
    monkeypatch.setattr(main, "deployment_block_reason", lambda sha: "")
    gate = _release_projection(main)["acceptance"]
    assert gate["ready"] is False
    assert gate["features"] == []
    assert gate["features_unavailable"] is True


def test_release_notes_skips_compare_when_running_matches_main(github, monkeypatch):
    from fastapi import Response
    from app import main

    refs, _, _, _ = github
    refs["main"] = RUNNING
    original = acceptance.api
    compares = []

    def api(path, data=None, **kwargs):
        if path.startswith("/compare/"):
            compares.append(path)
        return original(path, data)

    monkeypatch.setattr(acceptance, "api", api)
    monkeypatch.setattr(main.operations, "recent_operations", lambda *args, **kwargs: [
        {"code": "update_ok", "sha": RUNNING}])
    monkeypatch.setattr(main, "deployment_block_reason", lambda sha: "")
    gate = _release_projection(main)["acceptance"]
    assert gate["features"] == []
    assert gate["features_unavailable"] is False
    assert compares == []


def test_acceptance_page_drops_unsafe_feature_rows(monkeypatch):
    from app import main

    projected = main.project_acceptance_features({"features": [
        {"pr": True, "title": "bad\nsecond line"},
        {"pr": 1, "title": ""},
        {"pr": 4, "title": "\nkept-later"},
        {"pr": 12, "title": "   "},
        {"pr": 12, "title": "kept"},
        {"pr": "9", "title": "text only"},
        {"pr": 10_000_000, "title": "too large"},
    ]})
    assert projected == {"features": [
        {"pr": None, "title": "bad", "source": "unlinked"},
        {"pr": 12, "title": "kept", "source": "github"},
        {"pr": None, "title": "text only", "source": "unlinked"},
        {"pr": None, "title": "too large", "source": "unlinked"},
    ], "features_unavailable": False}
    assert main.project_acceptance_features({"features_unavailable": True, "features": [
        {"pr": 1, "title": "hidden"},
    ]}) == {"features": [], "features_unavailable": True}


def test_features_resolve_pull_requests_for_coordinator_commits(monkeypatch):
    _foundation_station(monkeypatch)
    acc = acceptance
    commits = [{"sha": "a" * 40, "commit": {"message": "[V0.8.0] some coordinated change"}}]

    def fake_api(path, *args, **kwargs):
        if path.startswith("/compare/"):
            return {"commits": commits}
        if "/commits/" in path and path.endswith("/pulls?per_page=1"):
            return [{"number": 77}]
        raise AssertionError(path)

    monkeypatch.setattr(acc, "api", fake_api)
    result = acc.features("b" * 40, "c" * 40)
    assert result["features"] == [{
        "pr": 77, "title": "[V0.8.0] some coordinated change", "source": "github",
        "url": "https://github.com/layho/web-app-init-base-env/pull/77"}]


def test_forge_provider_defaults_to_github_and_maps_gitea(monkeypatch):
    monkeypatch.delenv("APP_FORGE_BASE_URL", raising=False)
    monkeypatch.delenv("APP_FORGE_PROVIDER", raising=False)
    assert acceptance.forge_base() == "https://api.github.com"
    assert acceptance.forge_provider() == "github"
    headers = acceptance.forge_headers("ghp_x")
    assert headers["Authorization"] == "Bearer ghp_x"
    monkeypatch.setenv("APP_FORGE_BASE_URL", "http://127.0.0.1:3000/api/v1")
    monkeypatch.delenv("APP_FORGE_PROVIDER", raising=False)
    assert acceptance.forge_provider() == "gitea"
    monkeypatch.setenv("APP_FORGE_PROVIDER", "gitea")
    assert acceptance.forge_provider() == "gitea"
    headers = acceptance.forge_headers("gitea-token")
    assert headers["Authorization"] == "token gitea-token"
    monkeypatch.setenv("APP_FORGE_PROVIDER", "github")
    assert acceptance.forge_provider() == "github"


def test_forge_base_rejects_an_invalid_value(monkeypatch):
    monkeypatch.setenv("APP_FORGE_BASE_URL", "ftp://evil")
    with pytest.raises(acceptance.AcceptanceError, match="FORGE-CONFIG"):
        acceptance.forge_base()
    for value in ("https://git.layho.com/api/v1", "http://10.1.2.3:3000/api/v1",
                  "https://127.0.0.1:3000/api/v1", "http://127.0.0.1:3000/api/../v1",
                  "http://127.0.0.1:99999/api/v1", "http://127.0.0.1:not-a-port/api/v1",
                  "http://127.0.0.1\t:3000/api/v1", "http://127.0.0.1:3000/api/v1?",
                  "http://127.0.0.1:3000/api/v1#", "http://127.0.0.1:3000/api/v1?/",
                  "http://127.0.0.1:3000/api/v1#/"):
        monkeypatch.setenv("APP_FORGE_BASE_URL", value)
        with pytest.raises(acceptance.AcceptanceError, match="FORGE-CONFIG"):
            acceptance.forge_base()
        monkeypatch.delenv("APP_FORGE_PROVIDER", raising=False)
        assert acceptance.forge_provider() == "github"
    monkeypatch.setenv("APP_FORGE_BASE_URL", "http://127.0.0.1:3000/api/v1")
    assert acceptance.forge_base() == "http://127.0.0.1:3000/api/v1"


def test_loopback_forge_skips_the_github_proxy(monkeypatch):
    from io import BytesIO
    from app import github_budget
    monkeypatch.setenv("APP_FORGE_BASE_URL", "http://127.0.0.1:3000/api/v1")
    monkeypatch.setenv("APP_FORGE_PROVIDER", "gitea")
    monkeypatch.setenv("APP_GITHUB_TOKEN", "local-token")
    monkeypatch.setenv("BASE_GITHUB_BUDGET_ENABLED", "true")

    def routed(outbound):
        raise AssertionError(outbound.full_url)

    monkeypatch.setattr(github_budget, "github_request_route", routed)
    seen = {}

    class Opener:
        def open(self, request, timeout):
            seen["url"] = request.full_url
            seen["auth"] = request.get_header("Authorization")
            seen["tunnel"] = getattr(request, "_tunnel_host", None)
            return BytesIO(b'{"ok": true}')

    monkeypatch.setattr(acceptance, "build_opener", lambda *args: Opener())
    assert acceptance.github("/repos/layho/web-app-init-base-env/branches/main") == {"ok": True}
    assert seen["url"] == "http://127.0.0.1:3000/api/v1/repos/layho/web-app-init-base-env/branches/main"
    assert seen["auth"] == "token local-token"
    assert seen["tunnel"] is None


def test_malformed_forge_url_stays_an_acceptance_error(monkeypatch):
    from http.client import InvalidURL
    monkeypatch.setattr(acceptance, "github_token", lambda: "test-only")

    class Opener:
        def open(self, request, timeout):
            raise InvalidURL("control character in url")

    monkeypatch.setattr(acceptance, "build_opener", lambda *args: Opener())
    with pytest.raises(acceptance.AcceptanceError, match="GH-REST-NETWORK") as error:
        acceptance.github("/repos/layho/web-app-init-base-env")
    assert "control character" not in str(error.value)


def test_forge_provider_must_match_the_base(monkeypatch):
    monkeypatch.setattr(acceptance, "github_token", lambda: "test-only")
    monkeypatch.setenv("APP_FORGE_BASE_URL", "http://127.0.0.1:3000/api/v1")
    monkeypatch.setenv("APP_FORGE_PROVIDER", "github")
    with pytest.raises(acceptance.AcceptanceError, match="FORGE-CONFIG"):
        acceptance.github("/user")
    monkeypatch.delenv("APP_FORGE_BASE_URL", raising=False)
    monkeypatch.setenv("APP_FORGE_PROVIDER", "gitea")
    with pytest.raises(acceptance.AcceptanceError, match="FORGE-CONFIG"):
        acceptance.github("/user")


def test_status_state_reads_both_dialects():
    assert acceptance.status_state({"state": "success"}) == "success"
    assert acceptance.status_state({"status": "failure"}) == "failure"


def _gitea_receipt(monkeypatch, statuses, commits):
    monkeypatch.setenv("APP_FORGE_PROVIDER", "gitea")
    monkeypatch.setenv("APP_FORGE_BASE_URL", "http://127.0.0.1:3000/api/v1")

    def api(path, data=None, **kwargs):
        if path.startswith("/git/commits/"):
            return commits[path.rsplit("/", 1)[-1]]
        if "/statuses" in path:
            return statuses
        raise AssertionError(path)

    monkeypatch.setattr(acceptance, "api", api)


def test_gitea_exact_candidate_receipt_binds_the_merge(monkeypatch):
    head, base, merge, tree = "1" * 40, "2" * 40, "3" * 40, "4" * 40
    description = (
        f"run=57 job=exact-candidate head={head} base={base} merge={merge} tree={tree}")
    status = {"context": acceptance.ACTIONS_CONTEXT, "status": "success",
              "description": description, "creator": None,
              "created_at": "2026-12-07T08:27:35Z"}
    older = {**status, "status": "failure", "created_at": "2026-12-07T08:00:00Z"}
    commits = {merge: {"sha": merge, "parents": [{"sha": base}, {"sha": head}],
                       "tree": {"sha": tree}}}
    _gitea_receipt(monkeypatch, [older, status], commits)
    assert acceptance.test_evidence(merge) == {
        "test_head": head, "test_base": base, "tested_merge": merge, "tree": tree}


def test_gitea_nested_commit_tree_still_binds_the_receipt(monkeypatch):
    head, base, merge, tree = "1" * 40, "2" * 40, "3" * 40, "4" * 40
    description = (
        f"run=60 job=exact-candidate head={head} base={base} merge={merge} tree={tree}")
    status = {"context": acceptance.ACTIONS_CONTEXT, "status": "success",
              "description": description, "creator": None,
              "created_at": "2026-12-07T10:01:32Z"}
    commits = {merge: {"sha": merge, "parents": [{"sha": base}, {"sha": head}],
                       "commit": {"tree": {"sha": tree}}}}
    _gitea_receipt(monkeypatch, [status], commits)
    assert acceptance.test_evidence(merge)["tree"] == tree
    commits[merge] = {"sha": merge, "parents": [{"sha": base}, {"sha": head}]}
    _gitea_receipt(monkeypatch, [status], commits)
    with pytest.raises(acceptance.AcceptanceError, match="代码不一致"):
        acceptance.test_evidence(merge)


def test_gitea_receipt_rejects_foreign_creator_tree_mismatch_and_macci_only(monkeypatch):
    head, base, merge, tree = "1" * 40, "2" * 40, "3" * 40, "4" * 40
    description = (
        f"run=57 job=exact-candidate head={head} base={base} merge={merge} tree={tree}")
    good = {"context": acceptance.ACTIONS_CONTEXT, "status": "success",
            "description": description, "creator": None,
            "created_at": "2026-12-07T08:27:35Z"}
    commits = {merge: {"sha": merge, "parents": [{"sha": base}, {"sha": head}],
                       "tree": {"sha": tree}}}
    _gitea_receipt(monkeypatch, [{**good, "creator": {"login": "other"}}], commits)
    with pytest.raises(acceptance.AcceptanceError, match="创建者不可信"):
        acceptance.test_evidence(merge)
    commits[merge]["tree"]["sha"] = "5" * 40
    _gitea_receipt(monkeypatch, [good], commits)
    with pytest.raises(acceptance.AcceptanceError, match="代码不一致"):
        acceptance.test_evidence(merge)
    macci = {"context": acceptance.CONTEXT, "state": "success",
             "creator": {"login": acceptance.OWNER},
             "description": f"base={base} merge={merge} passed",
             "created_at": "2026-12-07T08:27:35Z"}
    _gitea_receipt(monkeypatch, [macci], commits)
    with pytest.raises(acceptance.AcceptanceError, match="Gitea Actions"):
        acceptance.test_evidence(merge)
    broken = {**good, "description": f"run=57 job=exact-candidate head=none base={base} merge={merge} tree={tree}"}
    _gitea_receipt(monkeypatch, [broken], commits)
    with pytest.raises(acceptance.AcceptanceError, match="不一致"):
        acceptance.test_evidence(merge)
    newer_failure = {**good, "status": "failure", "created_at": "2026-12-07T09:00:00Z"}
    _gitea_receipt(monkeypatch, [good, newer_failure], commits)
    with pytest.raises(acceptance.AcceptanceError, match="精确候选成功回执"):
        acceptance.test_evidence(merge)


def test_gitea_receipt_prefers_numeric_status_id_over_clock(monkeypatch):
    head, base, merge, tree = "1" * 40, "2" * 40, "3" * 40, "4" * 40
    description = (
        f"run=57 job=exact-candidate head={head} base={base} merge={merge} tree={tree}")
    good = {"context": acceptance.ACTIONS_CONTEXT, "status": "success",
            "description": description, "creator": None,
            "created_at": "2026-12-07T08:27:35Z"}
    commits = {merge: {"sha": merge, "parents": [{"sha": base}, {"sha": head}],
                       "tree": {"sha": tree}}}
    higher_id = {**good, "id": 9, "created_at": "2026-12-07T07:00:00Z"}
    lower_id = {**good, "id": 2, "status": "failure", "created_at": "2026-12-07T12:00:00Z"}
    display = {**good, "id": 99, "context": "delivery-ci / exact-candidate (pull_request)",
               "status": "failure", "created_at": "2026-12-07T13:00:00Z"}
    _gitea_receipt(monkeypatch, [lower_id, display, higher_id], commits)
    assert acceptance.test_evidence(merge)["tested_merge"] == merge
    losing = {**good, "id": 1, "created_at": "2026-12-07T12:00:00Z"}
    winning_failure = {**good, "id": 8, "status": "failure", "created_at": "2026-12-07T07:00:00Z"}
    _gitea_receipt(monkeypatch, [losing, winning_failure], commits)
    with pytest.raises(acceptance.AcceptanceError, match="精确候选成功回执"):
        acceptance.test_evidence(merge)


def test_gitea_features_keep_history_imports_and_current_pulls_apart(monkeypatch):
    _foundation_station(monkeypatch)
    monkeypatch.setenv("APP_FORGE_PROVIDER", "gitea")
    monkeypatch.setenv("APP_FORGE_BASE_URL", "http://127.0.0.1:3000/api/v1")
    head, merge = "a" * 40, "b" * 40
    commits = [
        {"sha": head, "commit": {"message": "Merge pull request 'P0' (#49)"}},
        {"sha": merge, "commit": {"message": "Merge " + head + " into " + ("c" * 40)}},
        {"sha": "d" * 40, "commit": {"message": "Fix the acceptance list (#445)"}},
        {"sha": "e" * 40, "commit": {"message": "暂缓：历史导入的旧需求"}},
        {"sha": "f" * 40, "commit": {"message": "普通提交没有编号"}},
        {"sha": "9" * 40, "commit": {"message": "Merge pull request #12 from a/b"}},
    ]
    pulls = [{"number": 49, "head": {"sha": head}, "merge_commit_sha": merge}]

    def api(path, *args, **kwargs):
        if path.startswith("/compare/"):
            return {"commits": commits}
        if path.startswith("/pulls?"):
            return pulls
        if path.endswith("/pulls?per_page=1") or path.endswith("/pull"):
            return []
        raise AssertionError(path)

    monkeypatch.setattr(acceptance, "api", api)
    items = acceptance.features("1" * 40, "2" * 40)["features"]
    assert [(item["pr"], item["source"]) for item in items] == [
        (49, "gitea"), (445, "github"), (None, "legacy_import"), (None, "unlinked"), (12, "github")]
    assert items[0]["url"] == "http://127.0.0.1:3000/layho/web-app-init-base-env/pulls/49"
    assert items[1]["url"] == "https://github.com/layho/web-app-init-base-env/pull/445"
    assert "url" not in items[2] and "url" not in items[3]


def test_acceptance_page_keeps_only_safe_feature_and_issue_urls(monkeypatch):
    from app import main
    _foundation_station(monkeypatch)
    projected = main.project_acceptance_features({"features": [
        {"pr": 49, "title": "current", "source": "gitea",
         "url": "http://127.0.0.1:3000/layho/web-app-init-base-env/pulls/49"},
        {"pr": 3, "title": "script", "source": "gitea", "url": "javascript:alert(1)"},
        {"pr": None, "title": "暂缓导入", "source": "legacy_import"},
    ]})
    assert projected["features"] == [
        {"pr": 49, "title": "current", "source": "gitea",
         "url": "http://127.0.0.1:3000/layho/web-app-init-base-env/pulls/49"},
        {"pr": 3, "title": "script", "source": "gitea"},
        {"pr": None, "title": "暂缓导入", "source": "legacy_import"},
    ]
    monkeypatch.setenv("APP_FORGE_PROVIDER", "gitea")
    monkeypatch.setenv("APP_FORGE_BASE_URL", "http://127.0.0.1:3000/api/v1")
    assert main.forge_page_url(49, "issues") == "http://127.0.0.1:3000/layho/web-app-init-base-env/issues/49"
    assert main.forge_page_url(49, "pulls") == "http://127.0.0.1:3000/layho/web-app-init-base-env/pulls/49"
    monkeypatch.delenv("APP_FORGE_PROVIDER", raising=False)
    monkeypatch.delenv("APP_FORGE_BASE_URL", raising=False)
    assert main.forge_page_url(49, "pulls") == "https://github.com/layho/web-app-init-base-env/pull/49"
    assert acceptance.status_state({"status": "pending", "state": None}) == "pending"
    assert acceptance.status_state(None) is None


def test_gitea_ancestry_uses_the_local_history(monkeypatch, tmp_path):
    import subprocess
    monkeypatch.setattr(acceptance, "ANCESTRY_CACHE", tmp_path / "ancestry-cache.json")
    monkeypatch.setenv("APP_FORGE_BASE_URL", "http://127.0.0.1:3000/api/v1")
    monkeypatch.setenv("APP_FORGE_PROVIDER", "gitea")
    calls = {}

    def fake_run(args, **kwargs):
        calls["args"] = args
        return subprocess.CompletedProcess(args=args, returncode=0)

    monkeypatch.setattr(acceptance.subprocess, "run", fake_run)
    assert acceptance.contains("a" * 40, "b" * 40) is True
    assert "merge-base" in calls["args"]
    assert "--is-ancestor" in calls["args"]
    acceptance.ANCESTRY_CACHE.unlink()

    def not_ancestor(args, **kwargs):
        return subprocess.CompletedProcess(args=args, returncode=1)

    monkeypatch.setattr(acceptance.subprocess, "run", not_ancestor)
    assert acceptance.contains("a" * 40, "b" * 40) is False
    acceptance.ANCESTRY_CACHE.unlink()

    def missing(args, **kwargs):
        return subprocess.CompletedProcess(args=args, returncode=128)

    monkeypatch.setattr(acceptance.subprocess, "run", missing)
    monkeypatch.setattr(acceptance, "api", lambda *_args, **_kwargs: {})
    with pytest.raises(acceptance.AcceptanceError, match="ANCESTRY"):
        acceptance.contains("a" * 40, "b" * 40)

    def timed_out(args, **kwargs):
        raise subprocess.TimeoutExpired(args, 15)

    monkeypatch.setattr(acceptance.subprocess, "run", timed_out)
    with pytest.raises(acceptance.AcceptanceError, match="ANCESTRY"):
        acceptance.contains("a" * 40, "b" * 40)

    def refused(args, **kwargs):
        raise AssertionError(args)

    monkeypatch.setattr(acceptance.subprocess, "run", refused)
    with pytest.raises(acceptance.AcceptanceError, match="ANCESTRY"):
        acceptance.contains("not-a-sha", "b" * 40)


def test_gitea_ancestry_falls_back_to_exact_compare_and_caches_only_proven_results(monkeypatch, tmp_path):
    import subprocess
    monkeypatch.setattr(acceptance, "ANCESTRY_CACHE", tmp_path / "ancestry-cache.json")
    monkeypatch.setenv("APP_FORGE_BASE_URL", "http://127.0.0.1:3000/api/v1")
    monkeypatch.setenv("APP_FORGE_PROVIDER", "gitea")
    monkeypatch.setattr(acceptance.subprocess, "run", lambda args, **kwargs:
                       subprocess.CompletedProcess(args=args, returncode=128))
    calls = []

    def compare(path, **kwargs):
        calls.append(path)
        return {"status": "behind"}

    monkeypatch.setattr(acceptance, "api", compare)
    assert acceptance.contains("a" * 40, "b" * 40) is True
    assert calls == [f"/compare/{'b' * 40}...{'a' * 40}"]
    monkeypatch.setattr(acceptance, "api", lambda *_args, **_kwargs: {"status": "diverged"})
    assert acceptance.contains("c" * 40, "d" * 40) is False
    monkeypatch.setattr(acceptance, "api", lambda *_args, **_kwargs: {"status": "behind"})
    assert acceptance.contains("e" * 40, "f" * 40) is True


def test_gitea_compare_without_status_uses_only_ancestor_side_count(monkeypatch, tmp_path):
    import subprocess
    monkeypatch.setattr(acceptance, "ANCESTRY_CACHE", tmp_path / "ancestry-cache.json")
    monkeypatch.setenv("APP_FORGE_BASE_URL", "http://127.0.0.1:3000/api/v1")
    monkeypatch.setenv("APP_FORGE_PROVIDER", "gitea")
    monkeypatch.setattr(acceptance.subprocess, "run", lambda args, **kwargs:
        subprocess.CompletedProcess(args=args, returncode=128))
    ancestor, descendant = "a" * 40, "b" * 40
    calls = []

    def forward_only(path, **_kwargs):
        calls.append(path)
        if path == f"/compare/{ancestor}...{descendant}":
            return {"total_commits": 7, "commits": []}
        if path == f"/compare/{descendant}...{ancestor}":
            return {"total_commits": 0, "commits": []}
        raise AssertionError(path)

    monkeypatch.setattr(acceptance, "api", forward_only)
    assert acceptance.contains(ancestor, descendant) is True
    assert calls == [f"/compare/{descendant}...{ancestor}"]
    assert acceptance.contains(ancestor, descendant) is True
    assert len(calls) == 1  # only the proven result was cached

    other_ancestor, other_descendant = "c" * 40, "d" * 40
    def diverged(path, **_kwargs):
        if path == f"/compare/{other_ancestor}...{other_descendant}":
            return {"total_commits": 5}
        if path == f"/compare/{other_descendant}...{other_ancestor}":
            return {"total_commits": 2}
        raise AssertionError(path)
    monkeypatch.setattr(acceptance, "api", diverged)
    assert acceptance.contains(other_ancestor, other_descendant) is False


def test_gitea_compare_uses_the_derived_repository(monkeypatch, tmp_path):
    import subprocess
    monkeypatch.setattr(acceptance, "ANCESTRY_CACHE", tmp_path / "ancestry-cache.json")
    monkeypatch.setenv("APP_FORGE_BASE_URL", "http://127.0.0.1:3000/api/v1")
    monkeypatch.setenv("APP_FORGE_PROVIDER", "gitea")
    monkeypatch.setattr(acceptance.subprocess, "run", lambda args, **kwargs:
        subprocess.CompletedProcess(args=args, returncode=128))
    calls = []

    def github(path, data=None, *, consumer="delivery"):
        calls.append(path)
        return {"total_commits": 0}

    monkeypatch.setattr(acceptance, "github", github)
    monkeypatch.setattr(acceptance, "api", lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("foundation")))
    import app.pr_tracking as tracking
    monkeypatch.setattr(tracking, "target", lambda: ("layho/xz-ti-hunter", "main"))
    assert acceptance.contains("a" * 40, "b" * 40) is True
    assert calls == ["/repos/layho/xz-ti-hunter/compare/" + ("b" * 40) + "..." + ("a" * 40)]


def _acceptance_body():
    return "[BASE_ACCEPTANCE] " + json.dumps({
        "schema": 1, "candidate_sha": RUNNING, "expected_main_sha": MAIN,
        "version": "0.1.2", "test_head": HEAD, "test_base": BASE,
        "tested_merge": MERGE, "tree": TREE,
    }, sort_keys=True, separators=(",", ":"))


def _acceptance_issue(**extra):
    issue = {
        "number": 91,
        "title": f"[BASE-ACCEPTANCE {RUNNING}]",
        "body": _acceptance_body(),
        "created_at": "2026-12-10T01:00:00Z",
        "state": "open",
    }
    issue.update(extra)
    return issue


def _published_comment(login, association):
    text = "[BASE_PUBLISHED] " + json.dumps({
        "candidate_sha": RUNNING, "main_sha": RUNNING, "executor": "macci-main-publish",
    }, sort_keys=True)
    return {
        "author_association": association,
        "user": {"login": login},
        "body": text,
        "created_at": "2026-12-10T02:00:00Z",
        "updated_at": "2026-12-10T02:00:00Z",
    }


def test_github_different_baseline_is_refused(github):
    github[2].append({
        "number": 91,
        "title": f"[BASE-ACCEPTANCE {RUNNING}]",
        "author_association": "OWNER",
        "state": "open",
        "body": "[BASE_ACCEPTANCE] {\"schema\":0}",
    })
    with pytest.raises(acceptance.AcceptanceError, match="不同发布基线"):
        acceptance.find_issue(f"[BASE-ACCEPTANCE {RUNNING}]", _acceptance_body())


def test_github_null_association_and_pull_request_key_are_not_issues(github):
    title = f"[BASE-ACCEPTANCE {RUNNING}]"
    payload = _acceptance_body()
    github[2].append({
        "number": 91, "title": title, "body": payload, "state": "open",
        "author_association": None, "user": {"login": acceptance.OWNER},
    })
    assert acceptance.find_issue(title, payload) is None
    github[2].clear()
    github[2].append({
        "number": 91, "title": title, "body": payload, "state": "open",
        "author_association": "OWNER", "user": {"login": acceptance.OWNER},
        "pull_request": None,
    })
    assert acceptance.find_issue(title, payload) is None


def test_gitea_lost_response_reuses_the_web_issue(monkeypatch, github):
    monkeypatch.setenv("APP_FORGE_PROVIDER", "gitea")
    monkeypatch.setattr(acceptance, "contains", lambda ancestor, descendant: ancestor == MAIN and descendant == RUNNING)
    monkeypatch.setattr(acceptance, "test_evidence", lambda sha: {
        "test_head": HEAD, "test_base": BASE, "tested_merge": MERGE, "tree": TREE})
    monkeypatch.setattr(acceptance, "features", lambda *args, **kwargs: {"features": [], "features_unavailable": True})
    original = acceptance.api

    def api(path, data=None, **kwargs):
        created = original(path, data, **kwargs)
        if path == "/issues" and isinstance(created, dict):
            created["user"] = {"login": "basepreview-web"}
            created["author_association"] = None
            created["pull_request"] = None
        return created

    monkeypatch.setattr(acceptance, "api", api)
    assert acceptance.submit(RUNNING, "0.1.2", True)["issue"] == 91
    acceptance.receipt_path(RUNNING).unlink()
    assert acceptance.submit(RUNNING, "0.1.2", True)["issue"] == 91
    assert len(github[2]) == 1


def test_gitea_different_baseline_superseded_and_silent_close(monkeypatch, github):
    monkeypatch.setenv("APP_FORGE_PROVIDER", "gitea")
    monkeypatch.setattr(acceptance, "contains", lambda ancestor, descendant: False)
    issue = {
        "number": 91, "title": f"[BASE-ACCEPTANCE {RUNNING}]", "state": "open",
        "author_association": None, "pull_request": None,
        "user": {"login": "basepreview-web"}, "body": "[BASE_ACCEPTANCE] {\"schema\":0}",
    }
    comments = []
    original = acceptance.api

    def api(path, data=None, **kwargs):
        if path == "/issues/91":
            return issue
        if path == "/issues/91/comments":
            return comments
        if path.startswith("/issues?"):
            return [issue]
        return original(path, data, **kwargs)

    monkeypatch.setattr(acceptance, "api", api)
    with pytest.raises(acceptance.AcceptanceError, match="不同发布基线"):
        acceptance.find_issue(f"[BASE-ACCEPTANCE {RUNNING}]", _acceptance_body())
    issue["state"] = "closed"
    comments.append({
        "author_association": None, "user": {"login": acceptance.OWNER},
        "body": acceptance.SUPERSEDED_MARKER + "{\"candidate_sha\":\"" + RUNNING + "\"}",
    })
    assert acceptance.superseded(91) is True
    assert acceptance.find_issue(f"[BASE-ACCEPTANCE {RUNNING}]", _acceptance_body()) is None
    comments.clear()
    assert acceptance.superseded(91) is False
    from datetime import datetime
    acceptance.RECEIPTS.mkdir(parents=True, exist_ok=True)
    acceptance.save_receipt(RUNNING, {"issue": 91, "decision": "accepted",
                                      "at": datetime.now().isoformat(), "test_head": HEAD})
    blocked = acceptance.state(RUNNING)
    assert blocked["state"] == "blocked"
    assert blocked.get("baseline_carried") is not True


def test_gitea_reject_is_blocked_only_by_a_trusted_issue(monkeypatch, github):
    monkeypatch.setenv("APP_FORGE_PROVIDER", "gitea")
    monkeypatch.setattr(acceptance, "contains", lambda ancestor, descendant: False)
    title = f"[BASE-ACCEPTANCE {RUNNING}]"
    github[2].append({
        "number": 91, "title": title, "state": "open", "body": "kept",
        "author_association": None, "pull_request": None, "user": {"login": "stranger"},
    })
    assert acceptance.find_issue(title, "kept") is None
    result = acceptance.reject(RUNNING, "0.1.2", "页面结果不符合预期", [])
    assert result["state"] == "rejected"
    assert len(github[2]) == 2
    github[2].clear()
    acceptance.receipt_path(RUNNING).unlink()
    github[2].append({
        "number": 91, "title": title, "state": "open", "body": "kept",
        "author_association": None, "pull_request": {"merged": False},
        "user": {"login": "basepreview-web"},
    })
    assert acceptance.find_issue(title, "kept") is None
    github[2].clear()
    github[2].append({
        "number": 91, "title": title, "state": "open", "body": "kept",
        "author_association": None, "pull_request": None,
        "user": {"login": "basepreview-web"},
    })
    with pytest.raises(acceptance.AcceptanceError, match="拒绝并发"):
        acceptance.reject(RUNNING, "0.1.2", "页面结果不符合预期", [])


def test_gitea_evidence_trusts_the_web_issue_and_the_owner_comment(monkeypatch):
    monkeypatch.setenv("APP_FORGE_PROVIDER", "gitea")
    issue = _acceptance_issue(author_association=None, pull_request=None,
                              user={"login": "basepreview-web"})
    evidence = acceptance.collect_release_evidence(issue, [_published_comment(acceptance.OWNER, None)])
    assert evidence["decision"] == "accepted"
    assert evidence["published_at"].startswith("2026-12-10T02:00:00")
    unpublished = acceptance.collect_release_evidence(
        issue, [_published_comment("basepreview-web", None)])
    assert unpublished["decision"] == "accepted"
    assert "published_at" not in unpublished
    assert acceptance.collect_release_evidence(
        _acceptance_issue(author_association=None, pull_request=None, user={"login": "stranger"}),
        [_published_comment(acceptance.OWNER, None)]) is None
    assert acceptance.collect_release_evidence(
        _acceptance_issue(author_association=None, pull_request=None),
        [_published_comment(acceptance.OWNER, None)]) is None
    assert acceptance.collect_release_evidence(
        _acceptance_issue(author_association=None, pull_request={"html_url": "http://127.0.0.1/pulls/1"},
                          user={"login": "basepreview-web"}),
        []) is None


def test_github_evidence_still_requires_the_owner_association(monkeypatch):
    monkeypatch.delenv("APP_FORGE_PROVIDER", raising=False)
    owned = _acceptance_issue(author_association="OWNER", user={"login": acceptance.OWNER})
    evidence = acceptance.collect_release_evidence(owned, [_published_comment(acceptance.OWNER, "OWNER")])
    assert evidence["published_at"].startswith("2026-12-10T02:00:00")
    assert acceptance.collect_release_evidence(
        _acceptance_issue(author_association=None, user={"login": acceptance.OWNER}),
        [_published_comment(acceptance.OWNER, "OWNER")]) is None
    assert acceptance.collect_release_evidence(
        owned, [_published_comment(acceptance.OWNER, None)])["decision"] == "accepted"
    assert "published_at" not in acceptance.collect_release_evidence(
        owned, [_published_comment(acceptance.OWNER, None)])


def test_commit_identity_supports_both_dialects(monkeypatch):
    from app import release_acceptance as ra
    assert ra._commit_id({"sha": "a" * 40}) == "a" * 40          # GitHub
    assert ra._commit_id({"id": "b" * 40}) == "b" * 40            # Gitea
    assert ra._commit_id({"sha": "c" * 40, "id": "d" * 40}) == "c" * 40
    with pytest.raises(ValueError):
        ra._commit_id({})


def test_issue_closes_between_main_read_and_issue_read(github, monkeypatch):
    refs, _, issues, _ = github
    acceptance.submit(RUNNING, "0.1.2", True)
    receipt = acceptance.load_receipt(RUNNING)
    api = acceptance.api

    def finish_publication(path, *args, **kwargs):
        if path == "/issues/91":
            refs["main"] = RUNNING
            issues[0]["state"] = "closed"
        return api(path, *args, **kwargs)

    monkeypatch.setattr(acceptance, "api", finish_publication)
    assert acceptance.state(RUNNING) == {
        "enabled": True, "state": "published", "issue": 91,
        "main_sha": RUNNING, "is_published": True}
    assert acceptance.load_receipt(RUNNING) == receipt


@pytest.mark.parametrize("response", [None, {}, {"total_commits": -1}, {"total_commits": False}])
def test_inconclusive_reverse_compare_cannot_authorize_publication(monkeypatch, response):
    monkeypatch.setattr(acceptance, "api", lambda *_: response)
    assert acceptance._gitea_compare_contains(HEAD, MAIN) is None
