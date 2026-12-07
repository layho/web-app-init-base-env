"""Forge base, auth header, merge route, and test-receipt reads.

The live test talks only to the dedicated loopback Gitea repository.
"""
import base64
import json
import os
from pathlib import Path
import stat
import pytest

import runner


def test_unset_forge_stays_on_github(monkeypatch):
    monkeypatch.delenv("MACCI_FORGE_API", raising=False)
    assert runner.forge_target() == ("github", "https://api.github.com")


@pytest.mark.parametrize("raw", [
    "https://git.layho.com",
    "https://git.layho.com/api/v1",
    "http://127.0.0.1:3000/api/v1",
    "http://127.0.0.1:3000/",
    "https://127.0.0.1:3000",
    "http://localhost:3000",
    "http://127.0.0.1",
    "http://10.0.0.8:3000",
    "http://127.0.0.1:0",
    "http://127.0.0.1:65536",
])
def test_forge_api_rejects_anything_except_explicit_loopback(monkeypatch, raw):
    monkeypatch.setenv("MACCI_FORGE_API", raw)
    with pytest.raises(ValueError):
        runner.forge_target()


def test_loopback_origin_selects_gitea_token_auth(monkeypatch):
    monkeypatch.setenv("MACCI_FORGE_API", "http://127.0.0.1:3000")
    assert runner.forge_target() == ("gitea", "http://127.0.0.1:3000/api/v1")


class _Response:
    def __init__(self, payload):
        self.payload = payload

    def read(self, _limit):
        return self.payload

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _install_opener(monkeypatch, payload, seen):
    class Opener:
        def open(self, request, timeout):
            seen["url"] = request.full_url
            seen["method"] = request.get_method()
            seen["auth"] = request.get_header("Authorization")
            seen["timeout"] = timeout
            return _Response(payload)

    def factory(*handlers):
        seen["handlers"] = handlers
        return Opener()

    monkeypatch.setattr(runner, "build_opener", factory)


def test_gitea_request_uses_token_header_and_rewrites_page_size(monkeypatch):
    monkeypatch.setenv("MACCI_FORGE_API", "http://127.0.0.1:3000")
    seen = {}
    _install_opener(monkeypatch, b'{"ok":true}', seen)
    assert runner.gitea_api("local-token", "http://127.0.0.1:3000/api/v1",
                            "/repos/layho/v080-gitea-contract-test/pulls?per_page=100&page=1") == {"ok": True}
    assert seen["url"] == "http://127.0.0.1:3000/api/v1/repos/layho/v080-gitea-contract-test/pulls?limit=50&page=1"
    assert seen["method"] == "GET"
    assert seen["auth"] == "token local-token"
    assert seen["timeout"] == 20
    assert any(isinstance(item, runner.ProxyHandler) and item.proxies == {} for item in seen["handlers"])
    assert any(isinstance(item, runner.NoRedirect) for item in seen["handlers"])


def test_created_ascending_becomes_oldest_within_the_page_cap(monkeypatch):
    monkeypatch.setenv("MACCI_FORGE_API", "http://127.0.0.1:3000")
    seen = {}
    _install_opener(monkeypatch, b"[]", seen)
    runner.gitea_api(
        "local-token", "http://127.0.0.1:3000/api/v1",
        "/repos/layho/v080-gitea-contract-test/pulls?state=open&sort=created&direction=asc&per_page=100&page=1")
    assert seen["url"].endswith("/pulls?state=open&limit=50&page=1&sort=oldest")


def test_clamped_gitea_page_does_not_hide_the_older_row(monkeypatch):
    monkeypatch.setenv("MACCI_FORGE_API", "http://127.0.0.1:3000")
    import merge_preview
    calls = []

    def fake(_token, path):
        calls.append(path)
        page = int(path.rsplit("page=", 1)[-1])
        if page == 1:
            return runner._GiteaPage(
                [{"number": 9, "created_at": "2026-12-06T22:00:00+08:00"}], 2)
        return runner._GiteaPage(
            [{"number": 2, "created_at": "2026-12-06T15:00:00+08:00"}], 2)

    monkeypatch.setattr(merge_preview, "api", fake)
    rows = merge_preview.all_pages("local-token", "/pulls?state=open&sort=created&direction=asc")
    assert [row["number"] for row in rows] == [2, 9]
    assert "per_page=50&page=1" in calls[0]
    assert "per_page=50&page=2" in calls[1]


def test_empty_page_does_not_finish_before_the_reported_total():
    page = runner._GiteaPage([], 4)
    assert runner.page_complete(page, 0, 50) is False
    assert runner.page_complete(page, 4, 50) is True


def test_pull_base_filter_uses_base_branch(monkeypatch):
    monkeypatch.setenv("MACCI_FORGE_API", "http://127.0.0.1:3000")
    seen = {}
    _install_opener(monkeypatch, b"[]", seen)
    runner.gitea_api(
        "local-token", "http://127.0.0.1:3000/api/v1",
        "/repos/layho/v080-gitea-contract-test/pulls?state=open&base=preview&sort=created&direction=asc&per_page=100")
    query = seen["url"].split("?", 1)[1]
    assert "base_branch=preview" in query
    assert "base=preview" not in query
    assert "sort=oldest" in query
    runner.gitea_api(
        "local-token", "http://127.0.0.1:3000/api/v1",
        "/repos/layho/v080-gitea-contract-test/issues?state=open&base=preview")
    assert "base=preview" in seen["url"].split("?", 1)[1]
    assert "base_branch=" not in seen["url"]


def test_incomplete_pages_fail_closed(monkeypatch):
    monkeypatch.setenv("MACCI_FORGE_API", "http://127.0.0.1:3000")
    import merge_preview

    def fake(_token, _path):
        return runner._GiteaPage([], 3)

    monkeypatch.setattr(merge_preview, "api", fake)
    with pytest.raises(ValueError):
        merge_preview.all_pages("local-token", "/pulls?state=open&base=preview")


def test_merge_pull_rejects_parent_segments():
    with pytest.raises(ValueError):
        runner.merge_pull("local-token", "layho/..", 1)


def test_compare_dots_are_not_path_traversal(monkeypatch):
    monkeypatch.setenv("MACCI_FORGE_API", "http://127.0.0.1:3000")
    seen = {}
    _install_opener(monkeypatch, b'{"commits":[],"total_commits":0}', seen)
    base, head = "a" * 40, "b" * 40
    assert runner.gitea_api(
        "local-token", "http://127.0.0.1:3000/api/v1",
        f"/repos/layho/v080-gitea-contract-test/compare/{base}...{head}") == {
            "commits": [], "total_commits": 0}
    assert seen["url"].endswith(f"/compare/{base}...{head}")


@pytest.mark.parametrize("path", [
    "/repos/../secret",
    "/repos/layho/repo/../../etc",
    "/repos//hidden",
    "https://git.layho.com/api/v1/repos/layho/repo",
    "/orgs/layho",
])
def test_gitea_path_rejects_escape(monkeypatch, path):
    monkeypatch.setenv("MACCI_FORGE_API", "http://127.0.0.1:3000")
    with pytest.raises(ValueError):
        runner.gitea_api("local-token", "http://127.0.0.1:3000/api/v1", path)


def test_empty_merge_body_is_success(monkeypatch):
    monkeypatch.setenv("MACCI_FORGE_API", "http://127.0.0.1:3000")
    _install_opener(monkeypatch, b"", {})
    assert runner.gitea_api(
        "local-token", "http://127.0.0.1:3000/api/v1",
        "/repos/layho/v080-gitea-contract-test/pulls/7/merge") is None


def test_gitea_api_rejects_a_different_origin(monkeypatch):
    monkeypatch.setenv("MACCI_FORGE_API", "http://127.0.0.1:3000")
    with pytest.raises(ValueError):
        runner.gitea_api("local-token", "https://git.layho.com/api/v1", "/repos/layho/repo")


def test_merge_pull_posts_gitea_do_field(monkeypatch):
    monkeypatch.setenv("MACCI_FORGE_API", "http://127.0.0.1:3000")
    seen = {}

    def fake(token, origin, path, data=None, method=None):
        seen.update(token=token, origin=origin, path=path, data=data, method=method)
        return {"merged": True}

    monkeypatch.setattr(runner, "gitea_api", fake)
    assert runner.merge_pull("local-token", "layho/v080-gitea-contract-test", 7) == {"merged": True}
    assert seen["method"] == "POST"
    assert seen["data"] == {"do": "merge"}
    assert seen["path"] == "/repos/layho/v080-gitea-contract-test/pulls/7/merge"
    assert seen["origin"] == "http://127.0.0.1:3000/api/v1"


def test_api_and_publisher_follow_the_selected_loopback(monkeypatch):
    monkeypatch.setenv("MACCI_FORGE_API", "http://127.0.0.1:3000")
    calls = []

    def fake(token, origin, path, data=None, method=None):
        calls.append((path, data, method))
        return {"sent": True}

    monkeypatch.setattr(runner, "gitea_api", fake)
    assert runner.api("local-token", "/repos/layho/v080-gitea-contract-test/statuses/" + "a" * 40,
                      {"state": "success"}) == {"sent": True}
    import merge_preview
    import publish_main
    with pytest.raises(ValueError):
        merge_preview.api("local-token", "/pulls/7")
    with pytest.raises(ValueError):
        publish_main.write_api("local-token", "/issues/7/comments", "POST", {"body": "ok"})
    monkeypatch.setenv("MACCI_ISOLATED_REPO", merge_preview.FOUNDATION_REPO)
    assert merge_preview.api("local-token", "/pulls/7") == {"sent": True}
    assert publish_main.write_api("local-token", "/issues/7/comments", "POST", {"body": "ok"}) == {"sent": True}
    monkeypatch.setenv("MACCI_ISOLATED_REPO", merge_preview.ISOLATED_REPO)
    assert merge_preview.api("local-token", "/pulls/8") == {"sent": True}
    assert calls[0][0].endswith("/statuses/" + "a" * 40)
    assert calls[0][1] == {"state": "success"}
    assert calls[1][0] == "/repos/" + merge_preview.FOUNDATION_REPO + "/pulls/7"
    assert calls[2] == ("/repos/" + merge_preview.FOUNDATION_REPO + "/issues/7/comments", {"body": "ok"}, "POST")
    assert calls[3][0] == "/repos/" + merge_preview.ISOLATED_REPO + "/pulls/8"


def _gitea_token():
    path = Path.home() / ".config/v080-gitea/token"
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd) as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise AssertionError("unsafe Gitea token file")
        token = stream.read(4096).strip()
    if not token or any(char.isspace() for char in token):
        raise AssertionError("Gitea token file is empty")
    return token


@pytest.mark.skipif(os.getenv("V080_GITEA_REAL_TEST") != "1", reason="requires the local Gitea contract repository")
def test_real_gitea_receipt_and_merge(monkeypatch):
    monkeypatch.setenv("MACCI_FORGE_API", "http://127.0.0.1:3000")
    for name in ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")
    token = _gitea_token()
    repo = "layho/v080-gitea-contract-test"
    origin = "http://127.0.0.1:3000/api/v1"
    newest = runner.api(token, f"/repos/{repo}/pulls?state=all&per_page=100")
    assert isinstance(newest, list) and isinstance(getattr(newest, "total", None), int)
    assert newest.total >= len(newest)
    ordered = runner.order_created(
        "/pulls?state=all&sort=created&direction=asc", list(newest))
    assert [row["created_at"] for row in ordered] == sorted(row["created_at"] for row in newest)
    oldest = runner.api(
        token, f"/repos/{repo}/pulls?state=all&sort=created&direction=asc&per_page=100")
    assert [row["number"] for row in oldest] == [row["number"] for row in ordered]
    suffix = os.urandom(4).hex()
    base_name = "macci-api-" + suffix
    head_name = base_name + "-head"
    project = runner.gitea_api(token, origin, "/repos/" + repo)
    assert project.get("full_name") == repo
    default = project["default_branch"]
    root = runner.branch_commit_sha(runner.gitea_api(token, origin, f"/repos/{repo}/branches/{default}"))
    runner.gitea_api(token, origin, f"/repos/{repo}/branches",
                     {"new_branch_name": base_name, "old_branch_name": default}, "POST")
    runner.gitea_api(token, origin, f"/repos/{repo}/branches",
                     {"new_branch_name": head_name, "old_branch_name": base_name}, "POST")
    runner.gitea_api(token, origin, f"/repos/{repo}/contents/macci-api-{suffix}.txt", {
        "branch": head_name,
        "message": "macci forge api probe",
        "content": base64.b64encode(b"macci forge api probe\n").decode(),
    }, "PUT")
    base = runner.branch_commit_sha(runner.gitea_api(token, origin, f"/repos/{repo}/branches/{base_name}"))
    head = runner.branch_commit_sha(runner.gitea_api(token, origin, f"/repos/{repo}/branches/{head_name}"))
    assert base == root and head != base
    compared = runner.gitea_api(token, origin, f"/repos/{repo}/compare/{base}...{head}")
    assert isinstance(compared.get("commits"), list) and compared.get("total_commits") == len(compared["commits"])
    assert compared["total_commits"] >= 1
    created = runner.gitea_api(token, origin, f"/repos/{repo}/pulls",
                               {"head": head_name, "base": base_name, "title": "macci api " + suffix}, "POST")
    number = created["number"]
    runner.status(token, repo, head, base, head, "success", "passed")
    statuses = runner.api(token, f"/repos/{repo}/commits/{head}/statuses?per_page=100")
    receipt = next(row for row in statuses if row.get("context") == runner.CONTEXT)
    assert runner.commit_status_state(receipt) == "success"
    assert receipt.get("description") == runner.description(base, head, "passed")
    posted = runner.merge_pull(token, repo, number)
    # Gitea 28.4.0 answers a successful merge with an empty body.
    assert posted is None or posted.get("merged") is True
    closed = runner.gitea_api(token, origin, f"/repos/{repo}/pulls/{number}")
    assert closed.get("merged") is True and closed.get("state") == "closed"
    print(json.dumps({"probe": suffix, "pr": number, "head": head, "base": base, "merged": True}))
