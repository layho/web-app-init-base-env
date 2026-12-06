"""Exercise the real acceptance producer and Main publisher against local Git."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from importlib import import_module
import json
from pathlib import Path
import subprocess
from urllib.error import URLError

import pytest

from app import release_acceptance as web


ROOT = Path(__file__).resolve().parents[2]


def git(path, *args):
    return subprocess.check_output(
        ["/usr/bin/git", "-c", "core.hooksPath=/dev/null", "-C", str(path), *args],
        stderr=subprocess.STDOUT, text=True, timeout=15,
    ).strip()


@dataclass
class Forge:
    bare: Path
    base: str
    head: str
    merge: str
    tree: str
    commit_messages: list = field(default_factory=list)
    issues: dict = field(default_factory=dict)
    comments: dict = field(default_factory=dict)
    statuses: list = field(default_factory=list)
    commit_prs: dict = field(default_factory=dict)
    lose_reply: bool = False
    push_count: int = 0

    def api(self, path, data=None, **_budget):
        if path.startswith("/branches/"):
            branch = path.split("/")[-1]
            return {"commit": {"sha": git(self.bare, "rev-parse", f"refs/heads/{branch}")}}
        if path.startswith("/compare/"):
            older, newer = path.removeprefix("/compare/").split("...")
            result = subprocess.run(["/usr/bin/git", "-C", self.bare, "merge-base", "--is-ancestor", older, newer],
                                    capture_output=True, text=True, timeout=15)
            assert result.returncode in {0, 1}, result.stderr
            return {"status": "ahead" if result.returncode == 0 else "behind", "commits": self.commit_messages}
        if path.startswith("/git/commits/"):
            result = git(self.bare, "show", "-s", "--format=%T %P", path.split("/")[-1]).split()
            return {"tree": {"sha": result[0]}, "parents": [{"sha": sha} for sha in result[1:]]}
        if "/statuses?" in path:
            return self.statuses
        if path.startswith("/commits/") and path.endswith("/pulls?per_page=1"):
            return self.commit_prs.get(path.split("/")[2], [])
        if path == "/issues" and data:
            number = len(self.issues) + 1
            row = {"number": number, "state": "open", "author_association": "OWNER",
                   "user": {"login": web.OWNER}, **data}
            self.issues[number] = row
            if self.lose_reply:
                self.lose_reply = False
                raise web.AcceptanceError("create response lost")
            return row
        if path.startswith("/issues?"):
            return list(self.issues.values())
        if path.endswith("/comments"):
            return self.comments.get(int(path.split("/")[2]), [])
        if path.startswith("/issues/"):
            return self.issues[int(path.split("/")[2])]
        raise AssertionError(path)

    def publisher_list(self, _token, path):
        if path == f"/commits/{self.merge}/pulls":
            return [{"merged_at": "2026-12-06T00:00:00Z", "merge_commit_sha": self.merge,
                     "base": {"ref": "preview", "repo": {"full_name": web.REPO}},
                     "head": {"sha": self.head}}]
        return self.api(path)

    def write(self, _token, path, method, data):
        number = int(path.split("/")[2])
        if method == "POST":
            self.comments.setdefault(number, []).append({
                "author_association": "OWNER", "user": {"login": web.OWNER}, **data,
            })
        elif method == "PATCH":
            self.issues[number].update(data)
        else:
            raise AssertionError(method)


@pytest.fixture
def delivery(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(ROOT / "deploy/macci"))
    publisher = import_module("publish_main")
    scratch = tmp_path / "repo"
    scratch.mkdir()
    git(scratch, "init", "-b", "main")
    git(scratch, "config", "user.name", "integration fixture")
    git(scratch, "config", "user.email", "integration@example.invalid")
    (scratch / "app").mkdir()
    (scratch / "app/release_notes.json").write_text('[{"version":"0.8.0","acceptance_required":true}]')
    git(scratch, "add", ".")
    git(scratch, "commit", "-m", "published baseline")
    base = git(scratch, "rev-parse", "HEAD")
    git(scratch, "switch", "-c", "agent")
    git(scratch, "commit", "--allow-empty", "-m", "candidate")
    head = git(scratch, "rev-parse", "HEAD")
    git(scratch, "switch", "-c", "preview", base)
    git(scratch, "merge", "--no-ff", "agent", "-m", f"Merge {head} into {base}")
    merge = git(scratch, "rev-parse", "HEAD")
    tree = git(scratch, "show", "-s", "--format=%T", merge)
    bare = tmp_path / "upstream.git"
    git(tmp_path, "init", "--bare", str(bare))
    git(scratch, "push", str(bare), "main", "preview")
    forge = Forge(bare, base, head, merge, tree, statuses=[{
        "context": web.CONTEXT, "creator": {"login": web.OWNER}, "state": "success",
        "description": f"base={base} merge={merge} passed",
    }])
    receipts = tmp_path / "receipts"
    monkeypatch.setenv("APP_RUNNING_SHA", merge)
    monkeypatch.setattr(web, "enabled", lambda: True)
    monkeypatch.setattr(web, "RECEIPTS", receipts)
    monkeypatch.setattr(web, "reader_acl_uid", lambda: None)
    monkeypatch.setattr(web, "api", forge.api)
    monkeypatch.setattr(publisher, "RECEIPTS", receipts)
    monkeypatch.setattr(publisher.m, "preview_target", lambda: None)
    monkeypatch.setattr(publisher.m, "PREVIEW_TARGET_CONFIG", tmp_path / "no-target.json")
    monkeypatch.setattr(publisher.m, "REMOTE", str(bare))
    monkeypatch.setattr(publisher.m, "api", lambda _, path: forge.api(path))
    monkeypatch.setattr(publisher.m, "all_pages", forge.publisher_list)

    def local_git(path, *args):
        if args[0] == "push":
            forge.push_count += 1
        if args[0] in {"fetch", "push"}:
            assert str(bare) in args
        return git(path, *args)

    monkeypatch.setattr(publisher.m, "git", local_git)
    monkeypatch.setattr(publisher, "write_api", forge.write)
    return forge, publisher


def test_feature_rollup_reaches_real_publisher_without_changing_authorization(delivery, monkeypatch):
    forge, publisher = delivery
    forge.commit_messages = [
        {"sha": forge.head, "commit": {"message": "Merge pull request #445 from topic"}},
        {"sha": forge.merge, "commit": {"message": "Merge coordinator head without PR"}},
        {"commit": {"message": "Repeated feature (#445)"}},
        *({"commit": {"message": f"Change {number} (#{number})"}} for number in range(500, 580)),
    ]
    forge.commit_prs[forge.merge] = [{"number": 447}]
    sent = web.submit(forge.merge, "0.8.0", True)
    issue = forge.issues[sent["issue"]]
    data = json.loads(issue["body"].removeprefix(publisher.MARKER))
    assert len(data["features"]) == 50
    assert [item["pr"] for item in data["features"][:2]] == [445, 447]
    assert sum(item["pr"] == 445 for item in data["features"]) == 1
    assert len({item["pr"] for item in data["features"]}) == 50
    assert publisher.parse(issue) == data
    wrong = {**issue, "body": publisher.MARKER + json.dumps({**data, "extra_scope": True})}
    assert publisher.parse(wrong) is None
    assert publisher.evidence("fixture", data)
    assert not publisher.evidence("fixture", {**data, "test_base": "f" * 40})

    def offline_once(*args):
        raise URLError("acknowledgement reply unavailable")

    monkeypatch.setattr(publisher, "write_api", offline_once)
    with pytest.raises(URLError):
        publisher.publish_one("fixture", sent["issue"])
    assert forge.push_count == 1 and forge.api("/branches/main")["commit"]["sha"] == forge.merge
    monkeypatch.setattr(publisher, "write_api", forge.write)
    assert publisher.publish_one("fixture", sent["issue"]) is True
    assert forge.push_count == 1 and issue["state"] == "closed"
    assert len(forge.comments[sent["issue"]]) == 1


def test_concurrent_submissions_share_one_issue_and_receipt(delivery):
    forge, publisher = delivery
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: web.submit(forge.merge, "0.8.0", True), range(2)))
    assert len(forge.issues) == 1
    assert results[0]["issue"] == results[1]["issue"]
    assert publisher.accepted("fixture", results[0]["issue"])["candidate_sha"] == forge.merge


def test_lost_create_reply_does_not_duplicate_a_matching_issue(delivery):
    forge, publisher = delivery
    forge.lose_reply = True
    with pytest.raises(web.AcceptanceError, match="response lost"):
        web.submit(forge.merge, "0.8.0", True)
    sent = web.submit(forge.merge, "0.8.0", True)
    assert len(forge.issues) == 1
    assert publisher.accepted("fixture", sent["issue"])["candidate_sha"] == forge.merge


def test_publisher_supersedes_changed_base_before_fresh_acceptance(delivery):
    forge, publisher = delivery
    previous = web.submit(forge.merge, "0.8.0", True)["issue"]
    git(forge.bare, "update-ref", "refs/heads/main", forge.head, forge.base)
    assert publisher.publish_one("fixture", previous) is False
    assert forge.push_count == 0
    assert forge.issues[previous]["state"] == "closed"
    assert forge.comments[previous][0]["body"].startswith(web.SUPERSEDED_MARKER)
    current = web.submit(forge.merge, "0.8.0", True)["issue"]
    assert current != previous
    assert publisher.accepted("fixture", current)["expected_main_sha"] == forge.head
    assert publisher.publish_one("fixture", current) is True
    assert forge.push_count == 1


@pytest.mark.xfail(strict=True, raises=web.AcceptanceError,
                   reason="#313 comment 7450819002: optional feature metadata breaks lost-response replay")
def test_lost_create_reply_reconciles_optional_feature_list_changes(delivery, monkeypatch):
    forge, publisher = delivery
    forge.lose_reply = True
    original = web.features
    attempts = iter([{"features": [], "features_unavailable": True}])
    forge.commit_messages = [{"commit": {"message": "Recovered Compare (#445)"}}]

    def transient_features(base, candidate):
        return next(attempts, None) or original(base, candidate)

    monkeypatch.setattr(web, "features", transient_features)
    with pytest.raises(web.AcceptanceError, match="response lost"):
        web.submit(forge.merge, "0.8.0", True)
    try:
        sent = web.submit(forge.merge, "0.8.0", True)
    except web.AcceptanceError as error:
        assert "不同发布基线" in str(error)
        raise
    assert len(forge.issues) == 1 and sent["issue"] == 1
    assert publisher.accepted("fixture", 1)["candidate_sha"] == forge.merge
