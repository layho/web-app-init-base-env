"""Shared delivery queue. Local git only; no forge and no installed coordinator."""
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import urllib.error

import pytest

SOURCE = Path(__file__).resolve().parents[1] / "deploy" / "app-init"
sys.path.insert(0, str(SOURCE))
import app_coordinator
import delivery_lane
import upgrade_scheduler as sched

PREVIEW = "1" * 40
MAIN = "2" * 40
HEAD = "3" * 40
MERGE = "4" * 40
AUTHOR = {
    "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "t@example.com",
}


def facts(**over):
    base = {
        "policy": "auto_main", "preview": PREVIEW, "main": MAIN, "head": HEAD,
        "base_ref": "preview", "upgrade": False, "ever_tested": True,
        "contains_main": True, "contains_preview": False,
        "receipt_head": HEAD, "receipt_base": PREVIEW, "receipt_merge": MERGE,
        "computed_merge": MERGE, "preview_conflict": False, "recovery_conflict": False,
        "main_can_fast_forward": True, "acceptance_ready": False,
    }
    base.update(over)
    return base


def test_single_runtime_retargets_a_main_ancestor_and_holds_the_rest():
    assert delivery_lane.queue_action(facts(runtime_mode="single", base_ref="preview")) == "retarget_main"
    assert delivery_lane.queue_action(facts(
        runtime_mode="single", base_ref="preview", contains_main=False)) == "wait_test"
    assert delivery_lane.queue_action(facts(
        runtime_mode="single", base_ref="preview", upgrade=True)) == "wait_test"
    assert delivery_lane.queue_action(facts(upgrade=True, base_ref="main")) == "retarget_preview"
    assert delivery_lane.queue_action(facts(
        runtime_mode="single", policy="auto_main", base_ref="main",
        preview=MAIN, main=MAIN, receipt_base=MAIN, computed_merge=MERGE,
        contains_main=True, main_can_fast_forward=True)) == "publish_preview"


def test_queue_keeps_one_decision_for_both_policies():
    assert delivery_lane.queue_action(facts()) == "publish_preview"
    assert delivery_lane.queue_action(facts(contains_main=False)) == "recover_merge"
    assert delivery_lane.queue_action(facts(
        contains_main=False, receipt_base=MAIN,
        preview_contains_head=True, main_contains_head=True)) == "done"
    assert delivery_lane.queue_action(facts(receipt_base=MAIN)) == "recover_merge"
    assert delivery_lane.queue_action(facts(main_can_fast_forward=False)) == "recover_merge"
    assert delivery_lane.queue_action(facts(ever_tested=False)) == "wait_test"
    assert delivery_lane.queue_action(facts(upgrade=True, base_ref="main")) == "retarget_preview"
    assert delivery_lane.queue_action(facts(contains_main=False, recovery_conflict=True)) == "repair"
    assert delivery_lane.queue_action(facts(preview=MERGE, main=MERGE, receipt_base=MERGE)) == "done"
    assert delivery_lane.queue_action(facts(preview=MERGE, main_can_fast_forward=False)) == "recover_merge"
    waiting = facts(policy="acceptance", preview=MERGE, receipt_base=MERGE, main_can_fast_forward=True)
    assert delivery_lane.queue_action(waiting) == "wait_acceptance"
    assert delivery_lane.queue_action(facts(
        policy="acceptance", main_can_fast_forward=False)) == "publish_preview"
    assert delivery_lane.queue_action(facts(
        version_due=True, preview_contains_head=True, main_contains_head=True)) == "record_version"
    assert delivery_lane.queue_action(facts(
        pr_open=True, preview_contains_head=True, receipt_merge=PREVIEW)) == "reconcile_merged"
    assert delivery_lane.main_publish_action({
        "policy": "acceptance", "preview_contains_candidate": True,
        "main_contains_candidate": False, "acceptance_ready": True,
        "baseline_matches": False, "expected_is_ancestor": False,
        "main_can_fast_forward": False,
    }) == "supersede"


def git(folder, *args, check=True):
    env = {**os.environ, **AUTHOR, "GIT_TERMINAL_PROMPT": "0"}
    folder = Path(folder)
    if args and args[0] == "init" and not folder.exists():
        folder.mkdir(parents=True)
    completed = subprocess.run(["git", "-C", str(folder), *args], text=True,
                               capture_output=True, env=env, check=False)
    if check and completed.returncode:
        raise AssertionError(completed.stderr)
    return completed


def commit(folder, name, content, message):
    path = Path(folder) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    git(folder, "add", name)
    git(folder, "commit", "-q", "-m", message)
    return git(folder, "rev-parse", "HEAD").stdout.strip()


def run_for(folder):
    def run(args, env=None):
        return subprocess.run(["git", "--git-dir", str(folder), *args], text=True,
                              capture_output=True, env=env, check=False)
    return run


def test_combine_keeps_business_and_upgrade_and_stops_on_conflict(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "checkout", "-q", "-b", "main")
    base = commit(repo, "business.txt", "biz\n", "base")
    commit(repo, "upgrade.txt", "old\n", "upgrade-old")
    git(repo, "branch", "feature")
    upgraded = commit(repo, "upgrade.txt", "v0810\n", "upgrade")
    git(repo, "checkout", "-q", "feature")
    business = commit(repo, "business.txt", "biz-kept\n", "business")
    merged, paths = delivery_lane.combine(run_for(repo / ".git"), business, [upgraded, base])
    assert paths == []
    assert git(repo, "merge-base", "--is-ancestor", business, merged).returncode == 0
    assert git(repo, "merge-base", "--is-ancestor", upgraded, merged).returncode == 0
    assert git(repo, "show", merged + ":business.txt").stdout == "biz-kept\n"
    assert git(repo, "show", merged + ":upgrade.txt").stdout == "v0810\n"
    again, more = delivery_lane.combine(run_for(repo / ".git"), merged, [upgraded, base])
    assert again == merged and more == []
    git(repo, "checkout", "-q", "main")
    commit(repo, "business.txt", "other\n", "conflict-main")
    conflict, conflict_paths = delivery_lane.combine(
        run_for(repo / ".git"), business, [git(repo, "rev-parse", "HEAD").stdout.strip()])
    assert conflict is None
    assert "business.txt" in conflict_paths


def test_same_tree_commit_does_not_loop(tmp_path):
    repo = tmp_path / "retest"
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "checkout", "-q", "-b", "main")
    head = commit(repo, "business.txt", "biz\n", "base")
    first = delivery_lane.same_tree_commit(run_for(repo / ".git"), head, "Retest once")
    second = delivery_lane.same_tree_commit(run_for(repo / ".git"), first, "Retest once")
    assert first != head
    assert second == first


def test_locks_are_per_repository(tmp_path, monkeypatch):
    monkeypatch.setattr(delivery_lane, "LOCK_ROOT", tmp_path / "locks")
    first = delivery_lane.try_lock("layho/xz-ti-hunter")
    other = delivery_lane.try_lock("layho/other-app")
    blocked = delivery_lane.try_lock("layho/xz-ti-hunter")
    assert first is not None and other is not None and blocked is None
    first.release()
    other.release()
    again = delivery_lane.try_lock("layho/xz-ti-hunter")
    assert again is not None
    again.release()


def load_merge():
    path = Path(__file__).resolve().parents[1] / "deploy" / "macci" / "merge_refresh.py"
    spec = importlib.util.spec_from_file_location("delivery_merge_refresh", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.clear_cache()
    return module


def _http_error(code, message):
    body = ('{"message":"' + message + '","url":"https://git.layho.com/api/swagger"}').encode()
    return urllib.error.HTTPError(
        "http://127.0.0.1:3000/api/v1/repos/layho/xz-ti-hunter/pulls/35/merge",
        code, "Bad Request", None, io.BytesIO(body))


class Forge:
    def __init__(self, origin):
        self.origin = origin
        self.prs = []
        self.statuses = {}
        self.issues = []
        self.calls = []
        self.allow_manual_merge = True
        self.has_pull_requests = True
        self.autodetect_manual_merge = False
        self.merge_rejection = None

    def ref(self, name):
        completed = git(self.origin, "rev-parse", "refs/heads/" + name, check=False)
        return completed.stdout.strip() if completed.returncode == 0 else ""

    def api(self, method, path, data=None):
        self.calls.append((method, path, data))
        if method == "GET" and path.startswith("/branches/"):
            return {"commit": {"id": self.ref(path.rsplit("/", 1)[1])}}
        if method == "GET" and path.startswith("/pulls"):
            for pr in self.prs:
                pr["head"]["sha"] = self.ref(pr["head"]["ref"])
            rows = [dict(pr) for pr in self.prs]
            if "state=open" in path:
                rows = [pr for pr in rows if pr.get("state") != "closed" and pr.get("merged") is not True]
            return rows
        if method == "POST" and path.endswith("/merge"):
            if not isinstance(data, dict) or data.get("do") != "manually-merged":
                raise AssertionError("merge method")
            if data.get("delete_branch_after_merge") is not False:
                raise AssertionError("delete branch")
            if self.merge_rejection is not None:
                raise self.merge_rejection
            if not self.allow_manual_merge:
                raise _http_error(
                    400, "merge strategy is not allowed or is invalid "
                    "[repo_id: 9, strategy: manually-merged]")
            number = int(path.split("/")[2])
            for pr in self.prs:
                if pr["number"] == number:
                    pr["state"] = "closed"
                    pr["merged"] = True
                    return {"state": "closed", "merged": True}
            return None
        if method == "PATCH" and path == "":
            if set(data or {}) != {"allow_manual_merge", "has_pull_requests"}:
                raise AssertionError("repo settings")
            if data.get("allow_manual_merge") is not True or data.get("has_pull_requests") is not True:
                raise AssertionError("manual merge settings")
            self.allow_manual_merge = True
            self.has_pull_requests = True
            return {
                "allow_manual_merge": True,
                "has_pull_requests": True,
                "autodetect_manual_merge": self.autodetect_manual_merge,
            }
        if method == "GET" and "/statuses" in path:
            head = path.split("/commits/")[1].split("/")[0]
            return self.statuses.get(head, [])
        if method == "GET" and path.startswith("/labels"):
            return [{"id": 7, "name": "preview-demand"}]
        if method == "GET" and path.startswith("/issues/"):
            number = int(path.rsplit("/", 1)[1])
            for item in self.issues:
                if item.get("number") == number:
                    return item
            return None
        if method == "GET" and path.startswith("/issues"):
            return [item for item in self.issues if item.get("state") == "open"]
        if method == "POST" and path == "/issues":
            item = {"number": len(self.issues) + 1, "state": "open",
                    "body": data["body"], "title": data["title"]}
            self.issues.append(item)
            return item
        if method == "PATCH" and path.startswith("/pulls/"):
            number = int(path.rsplit("/", 1)[1])
            for pr in self.prs:
                if pr["number"] == number:
                    pr["base"]["ref"] = data["base"]
                    return pr
            return None
        raise AssertionError(method + " " + path)


def repository(tmp_path, name):
    work = tmp_path / name
    origin = tmp_path / (name + ".git")
    work.mkdir()
    origin.mkdir()
    git(work, "init", "-q")
    git(work, "checkout", "-q", "-b", "main")
    commit(work, "business.txt", "biz\n", "base")
    commit(work, "upgrade.txt", "old\n", "old-upgrade")
    git(origin, "init", "--bare", "-q")
    git(origin, "config", "uploadpack.allowReachableSHA1InWant", "true")
    git(work, "remote", "add", "origin", str(origin))
    git(work, "push", "-q", "origin", "main")
    git(work, "branch", "preview")
    git(work, "push", "-q", "origin", "preview")
    return work, origin


def coordinator(tmp_path, origin, forge):
    token = tmp_path / "token"
    token.write_text("secret-token\n")
    coord = app_coordinator.Coordinator(
        "layho/xz-ti-hunter", "http://127.0.0.1:3000", token, load_merge())
    coord.auth_remote = lambda: str(origin)
    coord.api = forge.api
    return coord


def receipt(head, base, merge, tree=None, *, repo=None):
    """Formal delivery-ci description, the same field order as run 864.

    The publisher writes run, job, head, base, merge, and tree. tree=none is
    the empty substitution, not a second format. Pass the tested tree, or the
    repo that contains the merge commit.
    """
    if tree is None:
        tree = git(repo, "rev-parse", merge + "^{tree}").stdout.strip()
    description = (f"run=864 job=exact-candidate head={head} base={base} "
                   f"merge={merge} tree={tree}")
    return [{"context": "delivery-ci/exact-candidate", "status": "success",
             "created_at": "2026-12-14T00:00:00Z", "description": description}]


def test_stale_candidate_keeps_both_histories_and_a_restart_does_not_repeat(tmp_path, monkeypatch):
    monkeypatch.setattr(delivery_lane, "LOCK_ROOT", tmp_path / "locks")
    work, origin = repository(tmp_path, "hunter")
    old_preview = git(origin, "rev-parse", "refs/heads/preview").stdout.strip()
    git(work, "checkout", "-q", "-b", "agent/business", "preview")
    business = commit(work, "business.txt", "biz-kept\n", "business")
    git(work, "push", "-q", "origin", "agent/business")
    git(work, "checkout", "-q", "main")
    commit(work, "upgrade.txt", "v0810\n", "v0810")
    git(work, "push", "-q", "origin", "main")
    git(work, "checkout", "-q", "preview")
    git(work, "merge", "--no-ff", "-q", "-m", "old preview", "agent/business")
    git(work, "push", "-q", "origin", "preview")
    forge = Forge(origin)
    forge.statuses[business] = receipt(business, old_preview, "a" * 40, "f" * 40)
    forge.prs.append({
        "number": 35, "draft": False, "title": "[V0.1.1] test",
        "head": {"sha": business, "ref": "agent/business"},
        "base": {"ref": "preview", "sha": old_preview},
    })
    first = coordinator(tmp_path, origin, forge)
    first.tick()
    rebuilt = git(origin, "rev-parse", "refs/heads/agent/business").stdout.strip()
    assert rebuilt != business
    assert git(origin, "merge-base", "--is-ancestor", business, rebuilt).returncode == 0
    assert git(origin, "show", rebuilt + ":business.txt").stdout == "biz-kept\n"
    assert git(origin, "show", rebuilt + ":upgrade.txt").stdout == "v0810\n"
    assert git(origin, "rev-parse", "refs/heads/main").stdout.strip() != rebuilt
    second = coordinator(tmp_path, origin, forge)
    second.tick()
    assert git(origin, "rev-parse", "refs/heads/agent/business").stdout.strip() == rebuilt
    pushes = [call for call in forge.calls if call[0] == "POST"]
    assert pushes == []


def test_publish_moves_preview_and_main_together(tmp_path, monkeypatch):
    monkeypatch.setattr(delivery_lane, "LOCK_ROOT", tmp_path / "locks")
    work, origin = repository(tmp_path, "publish")
    git(work, "checkout", "-q", "main")
    commit(work, "upgrade.txt", "v0810\n", "v0810")
    git(work, "push", "-q", "origin", "main")
    git(work, "checkout", "-q", "preview")
    git(work, "merge", "--no-ff", "-q", "-m", "take upgrade", "main")
    git(work, "push", "-q", "origin", "preview")
    git(work, "checkout", "-q", "-b", "agent/business", "preview")
    business = commit(work, "business.txt", "biz-kept\n", "business")
    git(work, "push", "-q", "origin", "agent/business")
    preview = git(origin, "rev-parse", "refs/heads/preview").stdout.strip()
    merge = load_merge()
    folder = tmp_path / "calc"
    git(folder, "init", "--bare", "-q")
    git(folder, "fetch", "-q", str(origin), "refs/heads/preview:refs/heads/preview",
        business + ":refs/heads/head")
    built = merge.deterministic_merge(folder, preview, business)
    assert built
    forge = Forge(origin)
    forge.statuses[business] = receipt(business, preview, built, repo=folder)
    forge.prs.append({
        "number": 35, "draft": False, "title": "[V0.1.1] test",
        "head": {"sha": business, "ref": "agent/business"},
        "base": {"ref": "preview", "sha": preview},
    })
    coord = coordinator(tmp_path, origin, forge)
    commands = []
    original = coord.git

    def record(args, cwd=None, env=None):
        commands.append(args)
        return original(args, cwd=cwd, env=env)

    coord.git = record
    main_before = git(origin, "rev-parse", "refs/heads/main").stdout.strip()
    coord.tick()
    assert git(origin, "rev-parse", "refs/heads/preview").stdout.strip() == built
    assert git(origin, "rev-parse", "refs/heads/main").stdout.strip() == main_before
    assert git(origin, "show", built + ":business.txt").stdout == "biz-kept\n"
    assert git(origin, "show", built + ":upgrade.txt").stdout == "v0810\n"
    pushed = [args for args in commands if "push" in args]
    assert pushed and all("--atomic" not in args for args in pushed)
    assert all("--force" not in args and "--force-with-lease" not in args for args in commands)
    assert any(arg.endswith(":refs/heads/preview") for args in pushed for arg in args)
    assert not any(arg.endswith(":refs/heads/main") for args in pushed for arg in args)
    published_head = git(origin, "rev-parse", "refs/heads/agent/business").stdout.strip()
    coordinator(tmp_path, origin, forge).tick()
    assert git(origin, "rev-parse", "refs/heads/preview").stdout.strip() == built
    assert git(origin, "rev-parse", "refs/heads/main").stdout.strip() == main_before
    assert git(origin, "rev-parse", "refs/heads/agent/business").stdout.strip() == published_head
    merged = [call for call in forge.calls if call[0] == "POST" and str(call[1]).endswith("/merge")]
    assert len(merged) == 1 and merged[0][2]["do"] == "manually-merged"
    assert merged[0][2]["merge_commit_id"] == built
    assert forge.prs[0]["state"] == "closed"


def _tested_candidate(tmp_path, name):
    work, origin = repository(tmp_path, name)
    git(work, "checkout", "-q", "main")
    commit(work, "upgrade.txt", "v0810\n", "v0810")
    git(work, "push", "-q", "origin", "main")
    git(work, "checkout", "-q", "preview")
    git(work, "merge", "--no-ff", "-q", "-m", "take upgrade", "main")
    git(work, "push", "-q", "origin", "preview")
    git(work, "checkout", "-q", "-b", "agent/task44", "preview")
    business = commit(work, "business.txt", "biz-kept\n", "business")
    git(work, "push", "-q", "origin", "agent/task44")
    preview = git(origin, "rev-parse", "refs/heads/preview").stdout.strip()
    main = git(origin, "rev-parse", "refs/heads/main").stdout.strip()
    folder = tmp_path / (name + "-calc")
    git(folder, "init", "--bare", "-q")
    git(folder, "fetch", "-q", str(origin), "refs/heads/preview:refs/heads/preview",
        business + ":refs/heads/head")
    built = load_merge().deterministic_merge(folder, preview, business)
    tree = git(folder, "rev-parse", built + "^{tree}").stdout.strip()
    return origin, business, preview, main, built, tree


def _intent_coordinator(tmp_path, origin):
    forge = Forge(origin)
    coord = coordinator(tmp_path, origin, forge)
    intents = []

    def capture(folder, commit, refs):
        shown = coord.git(["--git-dir", folder, "rev-parse", commit + "^{tree}"])
        intents.append({"merge": commit, "tree": (shown.stdout or "").strip(), "refs": list(refs)})
        return False

    coord._push_refs = capture
    return forge, coord, intents


def _task_pull(head, base, *, draft=False, state="open", merged=False):
    return {
        "number": 44, "draft": draft, "state": state, "merged": merged,
        "title": "[V0.1.1] test",
        "head": {"sha": head, "ref": "agent/task44"},
        "base": {"ref": "preview", "sha": base},
    }


def test_ready_exact_candidate_intent_binds_tested_tree_and_merge(tmp_path, monkeypatch):
    """Ready exact receipt binds the tested tree and merge. The push stays local and unsent.

    A draft pull, a receipt tree that is not the rebuilt merge, or a tested tip
    without the acceptance receipt does not record a deployment intent.
    """
    monkeypatch.setattr(delivery_lane, "LOCK_ROOT", tmp_path / "locks")
    monkeypatch.setattr(app_coordinator, "_checkouts_for", lambda _repo: [])
    origin, business, preview, _main, built, tree = _tested_candidate(tmp_path, "intent")
    forge, coord, intents = _intent_coordinator(tmp_path, origin)
    forge.statuses[business] = receipt(business, preview, built, tree)
    forge.prs.append(_task_pull(business, preview))
    coord.tick()
    assert intents == [{"merge": built, "tree": tree, "refs": ["preview"]}]
    assert git(origin, "rev-parse", "refs/heads/preview").stdout.strip() == preview

    forge.prs[0] = _task_pull(business, preview, draft=True)
    intents.clear()
    coord.tick()
    assert intents == []

    forge.prs[0] = _task_pull(business, preview)
    forge.statuses[business] = receipt(business, preview, built, "e" * 40)
    coord.tick()
    assert intents == []
    assert git(origin, "rev-parse", "refs/heads/preview").stdout.strip() == preview

    held, held_business, held_preview, held_main, held_built, held_tree = _tested_candidate(
        tmp_path, "freeze")
    git(tmp_path / "freeze-calc", "push", "-q", str(held), held_built + ":refs/heads/preview")
    held_forge, held_coord, held_intents = _intent_coordinator(tmp_path, held)
    held_forge.statuses[held_business] = receipt(held_business, held_preview, held_built, held_tree)
    held_forge.prs.append(_task_pull(held_business, held_preview, state="closed", merged=True))
    held_coord.tick()
    assert held_intents == []
    assert git(held, "rev-parse", "refs/heads/preview").stdout.strip() == held_built
    assert git(held, "rev-parse", "refs/heads/main").stdout.strip() == held_main


def test_missing_or_malformed_receipt_fields_do_not_record_an_intent(tmp_path, monkeypatch):
    """The current publisher description is refused unless every field matches.

    delivery-ci writes run, job, head, base, merge, and tree, and substitutes
    tree=none when the tree is empty. Run 864 recorded a 40-hex tree. A
    three-field description is not another supported format, and a newer
    broken row does not uncover an older exact row. Several statuses in one
    second use the acceptance rank: a higher integer id is newer than a later
    clock, and rows without an id stay in timestamp order.
    """
    monkeypatch.setattr(delivery_lane, "LOCK_ROOT", tmp_path / "locks")
    monkeypatch.setattr(app_coordinator, "_checkouts_for", lambda _repo: [])
    origin, business, preview, _main, built, tree = _tested_candidate(tmp_path, "fields")
    forge, coord, intents = _intent_coordinator(tmp_path, origin)
    forge.prs.append(_task_pull(business, preview))
    stem = f"run=864 job=exact-candidate head={business} base={preview} merge={built}"
    exact = stem + f" tree={tree}"
    broken = [
        f"head={business} base={preview} merge={built}",
        stem,
        stem + " tree=none",
        stem + " tree=" + ("e" * 39),
        stem + " tree=" + ("e" * 40) + " extra",
        stem + " tree=" + ("g" * 40),
        f"run=864 job=exact-candidate head=none base={preview} merge={built} tree={tree}",
        f"run=864 job=exact-candidate head={business} base={preview} merge=none tree={tree}",
    ]
    for description in broken:
        forge.statuses[business] = [{
            "context": "delivery-ci/exact-candidate", "status": "success",
            "created_at": "2026-12-31T00:00:00Z", "description": description,
        }]
        intents.clear()
        coord.tick()
        assert intents == [], description
        assert git(origin, "rev-parse", "refs/heads/preview").stdout.strip() == preview
    forge.statuses[business] = [
        {"context": "delivery-ci/exact-candidate", "status": "success",
         "created_at": "2026-12-14T00:00:00Z", "description": exact},
        {"context": "delivery-ci/exact-candidate", "status": "success",
         "created_at": "2026-12-31T00:00:00Z", "description": stem + " tree=none"},
    ]
    coord.tick()
    assert intents == []
    stamp = "2026-12-31T00:00:01Z"

    def status(description, status_id, created_at):
        return {"id": status_id, "context": "delivery-ci/exact-candidate",
                "status": "success", "created_at": created_at,
                "description": description}

    forge.statuses[business] = [
        status(stem + " tree=none", 8, stamp),
        status(exact, 7, stamp),
    ]
    coord.tick()
    assert intents == []
    forge.statuses[business] = [
        status(exact, 10, stamp),
        status(stem + " tree=none", 9, stamp),
    ]
    coord.tick()
    assert intents == [{"merge": built, "tree": tree, "refs": ["preview"]}]
    intents.clear()
    forge.statuses[business] = [
        status(stem + " tree=none", 2, "2026-12-31T12:00:00Z"),
        status(exact, 11, "2026-12-31T07:00:00Z"),
    ]
    coord.tick()
    assert intents == [{"merge": built, "tree": tree, "refs": ["preview"]}]
    intents.clear()
    forge.statuses[business] = [{
        "context": "delivery-ci/exact-candidate", "status": "success",
        "created_at": "2026-12-31T00:00:00Z", "description": exact,
    }]
    coord.tick()
    assert intents == [{"merge": built, "tree": tree, "refs": ["preview"]}]


def test_accepted_preview_tip_fast_forwards_main_after_the_pull_closes(tmp_path, monkeypatch):
    monkeypatch.setattr(delivery_lane, "LOCK_ROOT", tmp_path / "locks")
    work, origin = repository(tmp_path, "accepted")
    git(work, "checkout", "-q", "main")
    commit(work, "upgrade.txt", "v0810\n", "v0810")
    git(work, "push", "-q", "origin", "main")
    git(work, "checkout", "-q", "preview")
    git(work, "merge", "--no-ff", "-q", "-m", "take upgrade", "main")
    git(work, "push", "-q", "origin", "preview")
    git(work, "checkout", "-q", "-b", "agent/business", "preview")
    business = commit(work, "business.txt", "biz-kept\n", "business")
    git(work, "push", "-q", "origin", "agent/business")
    preview = git(origin, "rev-parse", "refs/heads/preview").stdout.strip()
    merge = load_merge()
    folder = tmp_path / "calc"
    git(folder, "init", "--bare", "-q")
    git(folder, "fetch", "-q", str(origin), "refs/heads/preview:refs/heads/preview",
        business + ":refs/heads/head")
    built = merge.deterministic_merge(folder, preview, business)
    forge = Forge(origin)
    forge.statuses[business] = receipt(business, preview, built, repo=folder)
    forge.prs.append({
        "number": 35, "draft": False, "title": "[V0.1.1] test",
        "head": {"sha": business, "ref": "agent/business"},
        "base": {"ref": "preview", "sha": preview},
    })
    main_before = git(origin, "rev-parse", "refs/heads/main").stdout.strip()
    coordinator(tmp_path, origin, forge).tick()
    assert git(origin, "rev-parse", "refs/heads/preview").stdout.strip() == built
    assert git(origin, "rev-parse", "refs/heads/main").stdout.strip() == main_before
    station = tmp_path / "layho--accepted-preview"
    receipt_dir = station / "logs" / "release-acceptance"
    receipt_dir.mkdir(parents=True)
    payload = json.dumps({"issue": 91, "decision": "accepted", "at": "2026-12-21T00:00:00+00:00"})
    fd = os.open(receipt_dir / (built + ".json"), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(payload)
    stale = "[BASE_ACCEPTANCE] " + json.dumps(
        {"schema": 1, "candidate_sha": built, "expected_main_sha": "a" * 40},
        sort_keys=True, separators=(",", ":"))
    issue = {
        "number": 91, "state": "open", "title": "[BASE-ACCEPTANCE " + built + "]", "body": stale,
    }
    forge.issues.append(issue)
    monkeypatch.setattr(app_coordinator, "_checkouts_for", lambda _repo: [station])
    coordinator(tmp_path, origin, forge).tick()
    assert git(origin, "rev-parse", "refs/heads/main").stdout.strip() == main_before
    issue["body"] = "[BASE_ACCEPTANCE] " + json.dumps(
        {"schema": 1, "candidate_sha": built, "expected_main_sha": main_before},
        sort_keys=True, separators=(",", ":"))
    coordinator(tmp_path, origin, forge).tick()
    assert git(origin, "rev-parse", "refs/heads/main").stdout.strip() == built
    loose = tmp_path / "loose-preview"
    loose.mkdir()
    assert app_coordinator.read_acceptance_receipt(loose, built) is None


def test_unfetchable_head_does_not_block_the_other_request(tmp_path, monkeypatch):
    monkeypatch.setattr(delivery_lane, "LOCK_ROOT", tmp_path / "locks")
    work, origin = repository(tmp_path, "partial")
    git(work, "checkout", "-q", "-b", "agent/business", "preview")
    business = commit(work, "business.txt", "biz-kept\n", "business")
    git(work, "push", "-q", "origin", "agent/business")
    git(work, "checkout", "-q", "-b", "agent/other", "preview")
    other = commit(work, "other.txt", "other\n", "other")
    git(work, "push", "-q", "origin", "agent/other")
    preview = git(origin, "rev-parse", "refs/heads/preview").stdout.strip()
    merge = load_merge()
    folder = tmp_path / "calc"
    git(folder, "init", "--bare", "-q")
    git(folder, "fetch", "-q", str(origin), "refs/heads/preview:refs/heads/preview",
        business + ":refs/heads/head")
    built = merge.deterministic_merge(folder, preview, business)
    forge = Forge(origin)
    forge.statuses[business] = receipt(business, preview, built, repo=folder)
    forge.prs.append({
        "number": 1, "draft": False, "title": "other",
        "head": {"sha": other, "ref": "agent/other"},
        "base": {"ref": "preview", "sha": preview},
    })
    forge.prs.append({
        "number": 35, "draft": False, "title": "[V0.1.1] test",
        "head": {"sha": business, "ref": "agent/business"},
        "base": {"ref": "preview", "sha": preview},
    })
    coord = coordinator(tmp_path, origin, forge)
    original = coord.git

    def git_cmd(args, cwd=None, env=None):
        if any(other in str(arg) for arg in args):
            return subprocess.CompletedProcess(args, 1, "", "missing")
        return original(args, cwd=cwd, env=env)

    coord.git = git_cmd
    main_before = git(origin, "rev-parse", "refs/heads/main").stdout.strip()
    coord.tick()
    assert git(origin, "rev-parse", "refs/heads/preview").stdout.strip() == built
    assert git(origin, "rev-parse", "refs/heads/main").stdout.strip() == main_before
    assert git(origin, "rev-parse", "refs/heads/agent/other").stdout.strip() == other


def test_main_move_during_the_test_rebuilds_instead_of_publishing(tmp_path, monkeypatch):
    monkeypatch.setattr(delivery_lane, "LOCK_ROOT", tmp_path / "locks")
    work, origin = repository(tmp_path, "moved")
    git(work, "checkout", "-q", "-b", "agent/business", "preview")
    business = commit(work, "business.txt", "biz-kept\n", "business")
    git(work, "push", "-q", "origin", "agent/business")
    preview = git(origin, "rev-parse", "refs/heads/preview").stdout.strip()
    git(work, "checkout", "-q", "main")
    commit(work, "upgrade.txt", "v0810\n", "v0810")
    git(work, "push", "-q", "origin", "main")
    moved = git(origin, "rev-parse", "refs/heads/main").stdout.strip()
    forge = Forge(origin)
    forge.statuses[business] = receipt(business, preview, "b" * 40, "f" * 40)
    forge.prs.append({
        "number": 36, "draft": False, "title": "feature",
        "head": {"sha": business, "ref": "agent/business"},
        "base": {"ref": "preview", "sha": preview},
    })
    coordinator(tmp_path, origin, forge).tick()
    assert git(origin, "rev-parse", "refs/heads/preview").stdout.strip() == preview
    assert git(origin, "rev-parse", "refs/heads/main").stdout.strip() == moved
    rebuilt = git(origin, "rev-parse", "refs/heads/agent/business").stdout.strip()
    assert git(origin, "merge-base", "--is-ancestor", business, rebuilt).returncode == 0
    assert git(origin, "merge-base", "--is-ancestor", moved, rebuilt).returncode == 0


def test_preview_without_main_resumes_after_restart(tmp_path, monkeypatch):
    monkeypatch.setattr(delivery_lane, "LOCK_ROOT", tmp_path / "locks")
    work, origin = repository(tmp_path, "resume")
    git(work, "checkout", "-q", "-b", "agent/business", "preview")
    business = commit(work, "business.txt", "biz-kept\n", "business")
    git(work, "push", "-q", "origin", "agent/business")
    preview_before = git(origin, "rev-parse", "refs/heads/preview").stdout.strip()
    merge = load_merge()
    folder = tmp_path / "calc"
    git(folder, "init", "--bare", "-q")
    git(folder, "fetch", "-q", str(origin),
        "refs/heads/preview:refs/heads/preview", business + ":refs/heads/head")
    built = merge.deterministic_merge(folder, preview_before, business)
    git(folder, "update-ref", "refs/heads/built", built)
    git(origin, "fetch", "-q", str(folder), "refs/heads/built:refs/heads/preview")
    main_before = git(origin, "rev-parse", "refs/heads/main").stdout.strip()
    forge = Forge(origin)
    forge.statuses[business] = receipt(business, preview_before, built, repo=origin)
    coordinator(tmp_path, origin, forge).tick()
    assert git(origin, "rev-parse", "refs/heads/main").stdout.strip() == main_before
    assert git(origin, "rev-parse", "refs/heads/preview").stdout.strip() == built
    assert git(origin, "show", built + ":business.txt").stdout == "biz-kept\n"
    coordinator(tmp_path, origin, forge).tick()
    assert git(origin, "rev-parse", "refs/heads/main").stdout.strip() == main_before


def test_conflict_opens_one_repair_and_rejected_push_is_not_forced(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(delivery_lane, "LOCK_ROOT", tmp_path / "locks")
    work, origin = repository(tmp_path, "conflict")
    git(origin, "config", "receive.denyNonFastforwards", "true")
    git(work, "checkout", "-q", "-b", "agent/business", "preview")
    business = commit(work, "business.txt", "biz-kept\n", "business")
    git(work, "push", "-q", "origin", "agent/business")
    git(work, "checkout", "-q", "main")
    commit(work, "business.txt", "upgrade-biz\n", "conflict")
    git(work, "push", "-q", "origin", "main")
    preview = git(origin, "rev-parse", "refs/heads/preview").stdout.strip()
    forge = Forge(origin)
    forge.statuses[business] = receipt(business, preview, "c" * 40, "f" * 40)
    forge.prs.append({
        "number": 37, "draft": False, "title": "feature",
        "head": {"sha": business, "ref": "agent/business"},
        "base": {"ref": "preview", "sha": preview},
    })
    coordinator(tmp_path, origin, forge).tick()
    coordinator(tmp_path, origin, forge).tick()
    created = [call for call in forge.calls if call[0] == "POST" and call[1] == "/issues"]
    assert len(created) == 1
    assert "delivery-conflict: " in created[0][2]["body"]
    assert git(origin, "rev-parse", "refs/heads/agent/business").stdout.strip() == business
    coord = coordinator(tmp_path, origin, forge)
    recorded = []
    original = coord.git

    def record(args, cwd=None, env=None):
        recorded.append(args)
        if "push" in args:
            class Rejected:
                returncode = 1
                stdout = ""
                stderr = "http://layho:secret-token@127.0.0.1/repo.git non-fast-forward"
            return Rejected()
        return original(args, cwd=cwd, env=env)

    coord.git = record
    assert coord._push(str(origin), business, "main") is False
    assert recorded and "--force" not in recorded[-1] and "--force-with-lease" not in recorded[-1]
    captured = capsys.readouterr().out
    assert "non-fast-forward" in captured
    assert "secret-token" not in captured


def test_two_applications_publish_in_parallel(tmp_path, monkeypatch):
    monkeypatch.setattr(delivery_lane, "LOCK_ROOT", tmp_path / "locks")
    origins = []
    forges = []
    coords = []
    for name in ("alpha", "beta"):
        work, origin = repository(tmp_path, name)
        git(work, "checkout", "-q", "-b", "agent/business", "preview")
        business = commit(work, "business.txt", name + "\n", "business")
        git(work, "push", "-q", "origin", "agent/business")
        preview = git(origin, "rev-parse", "refs/heads/preview").stdout.strip()
        merge = load_merge()
        folder = tmp_path / (name + "-calc")
        git(folder, "init", "--bare", "-q")
        git(folder, "fetch", "-q", str(origin),
            "refs/heads/preview:refs/heads/preview", business + ":refs/heads/head")
        built = merge.deterministic_merge(folder, preview, business)
        forge = Forge(origin)
        forge.statuses[business] = receipt(business, preview, built, repo=folder)
        forge.prs.append({
            "number": 1, "draft": False, "title": "feature",
            "head": {"sha": business, "ref": "agent/business"},
            "base": {"ref": "preview", "sha": preview},
        })
        coord = coordinator(tmp_path / name, origin, forge)
        coord.repo = "layho/" + name + "-app"
        origins.append(origin)
        forges.append(forge)
        coords.append((coord, built))
    errors = []

    def run(coord):
        try:
            coord.tick()
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(coord,)) for coord, _built in coords]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    for origin, (coord, built) in zip(origins, coords):
        assert git(origin, "rev-parse", "refs/heads/preview").stdout.strip() == built
        assert git(origin, "rev-parse", "refs/heads/main").stdout.strip() != built


def test_record_release_is_stable_and_skips_a_missing_note(tmp_path):
    work = tmp_path / "notes"
    work.mkdir()
    git(work, "init", "-q")
    merge = load_merge()
    plain = commit(work, "business.txt", "biz\n", "base")
    assert merge.version_due(work, plain, "[V0.1.1] 测试") is False
    assert merge.record_release(work, plain, "[V0.1.1] 测试") is None
    notes = (
        '[\n  {"version": "0.1.0", "title": "应用初始化", "summary": "应用初始化",\n'
        '   "changes": ["应用初始化"], "acceptance_required": true,\n'
        '   "acceptance_status": "pending", "validation_steps": []}\n]\n'
    )
    head = commit(work, "app/release_notes.json", notes, "notes")
    first = merge.record_release(work, head, "[V0.1.1] 测试")
    lane_first = delivery_lane.record_release(run_for(work / ".git"), head, "[V0.1.1] 测试")
    second = merge.record_release(work, head, "[V0.1.1] 测试")
    assert first and first == second == lane_first
    assert '"version": "0.1.1"' in git(work, "show", first + ":app/release_notes.json").stdout
    assert merge.version_due(work, first, "[V0.1.1] 测试") is False
    assert merge.record_release(work, first, "[V0.1.1] 测试") is None


def test_version_note_lands_on_the_request_before_preview_moves(tmp_path, monkeypatch):
    monkeypatch.setattr(delivery_lane, "LOCK_ROOT", tmp_path / "locks")
    work, origin = repository(tmp_path, "versioned")
    notes = (
        '[\n  {"version": "0.1.0", "title": "应用初始化", "summary": "应用初始化",\n'
        '   "changes": ["应用初始化"], "acceptance_required": true,\n'
        '   "acceptance_status": "pending", "validation_steps": []}\n]\n'
    )
    git(work, "checkout", "-q", "main")
    commit(work, "app/release_notes.json", notes, "notes")
    git(work, "push", "-q", "origin", "main")
    git(work, "checkout", "-q", "preview")
    git(work, "merge", "--ff-only", "-q", "main")
    git(work, "push", "-q", "origin", "preview")
    git(work, "checkout", "-q", "-b", "agent/business", "preview")
    business = commit(work, "business.txt", "biz-kept\n", "business")
    git(work, "push", "-q", "origin", "agent/business")
    preview = git(origin, "rev-parse", "refs/heads/preview").stdout.strip()
    main_before = git(origin, "rev-parse", "refs/heads/main").stdout.strip()
    forge = Forge(origin)
    forge.statuses[business] = receipt(business, preview, "a" * 40, "f" * 40)
    forge.prs.append({
        "number": 35, "draft": False, "state": "open", "title": "[V0.1.1] 测试",
        "head": {"sha": business, "ref": "agent/business"},
        "base": {"ref": "preview", "sha": preview},
    })
    coordinator(tmp_path, origin, forge).tick()
    recorded = git(origin, "rev-parse", "refs/heads/agent/business").stdout.strip()
    assert recorded != business
    assert git(origin, "merge-base", "--is-ancestor", business, recorded).returncode == 0
    assert '"version": "0.1.1"' in git(origin, "show", recorded + ":app/release_notes.json").stdout
    assert git(origin, "rev-parse", "refs/heads/preview").stdout.strip() == preview
    assert git(origin, "rev-parse", "refs/heads/main").stdout.strip() == main_before
    coordinator(tmp_path, origin, forge).tick()
    assert git(origin, "rev-parse", "refs/heads/agent/business").stdout.strip() == recorded
    assert git(origin, "rev-parse", "refs/heads/preview").stdout.strip() == preview
    assert not any(call[0] == "POST" and str(call[1]).endswith("/merge") for call in forge.calls)


def test_historical_merge_helper_still_records_the_version_note(tmp_path, monkeypatch):
    """An app installed earlier has a merge helper with no version functions."""
    monkeypatch.setattr(delivery_lane, "LOCK_ROOT", tmp_path / "locks")
    work, origin = repository(tmp_path, "historical")
    notes = (
        '[\n  {"version": "0.1.0", "title": "应用初始化", "summary": "应用初始化",\n'
        '   "changes": ["应用初始化"], "acceptance_required": true,\n'
        '   "acceptance_status": "pending", "validation_steps": []}\n]\n'
    )
    git(work, "checkout", "-q", "main")
    commit(work, "app/release_notes.json", notes, "notes")
    git(work, "push", "-q", "origin", "main")
    git(work, "checkout", "-q", "preview")
    git(work, "merge", "--ff-only", "-q", "main")
    git(work, "push", "-q", "origin", "preview")
    git(work, "checkout", "-q", "-b", "agent/business", "preview")
    business = commit(work, "business.txt", "biz-kept\n", "business")
    git(work, "push", "-q", "origin", "agent/business")
    preview = git(origin, "rev-parse", "refs/heads/preview").stdout.strip()
    forge = Forge(origin)
    forge.prs.append({
        "number": 35, "draft": False, "state": "open", "title": "[V0.1.1] 测试",
        "head": {"sha": business, "ref": "agent/business"},
        "base": {"ref": "preview", "sha": preview},
    })

    class Historical:
        def deterministic_merge(self, folder, base, head):
            raise AssertionError("stale helper")

    coord = coordinator(tmp_path, origin, forge)
    coord.merge = Historical()
    coord.tick()
    recorded = git(origin, "rev-parse", "refs/heads/agent/business").stdout.strip()
    assert recorded != business
    assert '"version": "0.1.1"' in git(origin, "show", recorded + ":app/release_notes.json").stdout
    assert git(origin, "rev-parse", "refs/heads/preview").stdout.strip() == preview
    coord.tick()
    assert git(origin, "rev-parse", "refs/heads/agent/business").stdout.strip() == recorded


def test_refresh_copies_bytes_and_signals_only_that_coordinator(tmp_path, monkeypatch):
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    (runtime / "app_coordinator.py").write_bytes(b"coordinator-bytes")
    (runtime / "delivery_lane.py").write_bytes(b"lane-bytes")
    auto = tmp_path / "automation"
    project = auto / "hunter"
    project.mkdir(parents=True)
    target = project / "coordinator.py"
    target.write_bytes(b"old")
    target.chmod(0o700)
    skipped = auto / "Not_A_Project"
    skipped.mkdir()
    (skipped / "coordinator.py").write_bytes(b"leave")
    killed = []
    monkeypatch.setattr(sched.os, "kill", lambda pid, sig: killed.append((pid, sig)))

    def ps(args, **kwargs):
        class Completed:
            returncode = 0
            stdout = (
                "111 " + str(os.getuid()) + " python3 /tmp/other/coordinator.py\n"
                "222 " + str(os.getuid()) + " python3 " + str(target) + "\n"
            )
            stderr = ""
        return Completed()

    monkeypatch.setattr(sched.subprocess, "run", ps)
    sched.refresh_coordinators(runtime, auto)
    assert target.read_bytes() == b"coordinator-bytes"
    assert (project / "delivery_lane.py").read_bytes() == b"lane-bytes"
    assert (skipped / "coordinator.py").read_bytes() == b"leave"
    assert killed == [(222, sched.signal.SIGTERM)]


def delivered(tmp_path, name):
    work, origin = repository(tmp_path, name)
    git(work, "checkout", "-q", "-b", "agent/business", "preview")
    business = commit(work, "business.txt", "biz-kept\n", "business")
    git(work, "push", "-q", "origin", "agent/business")
    preview_before = git(origin, "rev-parse", "refs/heads/preview").stdout.strip()
    folder = tmp_path / (name + "-calc")
    git(folder, "init", "--bare", "-q")
    git(folder, "fetch", "-q", str(origin),
        "refs/heads/preview:refs/heads/preview", business + ":refs/heads/head")
    built = load_merge().deterministic_merge(folder, preview_before, business)
    git(folder, "update-ref", "refs/heads/built", built)
    git(origin, "fetch", "-q", str(folder), "refs/heads/built:refs/heads/preview")
    return origin, business, preview_before, built


def test_recorded_merge_enables_manual_strategy_without_autodetect(tmp_path, monkeypatch):
    monkeypatch.setattr(delivery_lane, "LOCK_ROOT", tmp_path / "locks")
    origin, business, preview_before, built = delivered(tmp_path, "manual")
    main_before = git(origin, "rev-parse", "refs/heads/main").stdout.strip()
    forge = Forge(origin)
    forge.allow_manual_merge = False
    forge.statuses[business] = receipt(business, preview_before, built, repo=origin)
    forge.prs.append({
        "number": 35, "draft": False, "state": "open", "title": "[V0.1.1] test",
        "head": {"sha": business, "ref": "agent/business"},
        "base": {"ref": "preview", "sha": preview_before},
    })
    coordinator(tmp_path, origin, forge).tick()
    assert forge.allow_manual_merge is True
    assert forge.autodetect_manual_merge is False
    assert forge.prs[0]["state"] == "closed" and forge.prs[0]["merged"] is True
    patches = [call for call in forge.calls if call[0] == "PATCH" and call[1] == ""]
    assert patches == [("PATCH", "", {
        "allow_manual_merge": True, "has_pull_requests": True})]
    merges = [call for call in forge.calls if call[0] == "POST" and str(call[1]).endswith("/merge")]
    assert len(merges) == 2 and merges[0][2] == merges[1][2]
    assert merges[0][2]["do"] == "manually-merged"
    assert merges[0][2]["merge_commit_id"] == built
    assert merges[0][2]["head_commit_id"] == business
    assert merges[0][2]["delete_branch_after_merge"] is False
    assert git(origin, "rev-parse", "refs/heads/preview").stdout.strip() == built
    assert git(origin, "rev-parse", "refs/heads/main").stdout.strip() == main_before
    assert git(origin, "rev-parse", "refs/heads/agent/business").stdout.strip() == business
    seen = len(forge.calls)
    coordinator(tmp_path, origin, forge).tick()
    later = forge.calls[seen:]
    assert not any(call[0] == "POST" and str(call[1]).endswith("/merge") for call in later)
    assert not any(call[0] == "PATCH" and call[1] == "" for call in later)


def test_unrelated_merge_rejection_does_not_change_repo_settings(tmp_path, monkeypatch):
    monkeypatch.setattr(delivery_lane, "LOCK_ROOT", tmp_path / "locks")
    origin, business, preview_before, built = delivered(tmp_path, "rejected")
    forge = Forge(origin)
    forge.merge_rejection = _http_error(400, "head commit does not match")
    forge.statuses[business] = receipt(business, preview_before, built, repo=origin)
    forge.prs.append({
        "number": 35, "draft": False, "state": "open", "title": "feature",
        "head": {"sha": business, "ref": "agent/business"},
        "base": {"ref": "preview", "sha": preview_before},
    })
    with pytest.raises(urllib.error.HTTPError):
        coordinator(tmp_path, origin, forge).tick()
    assert forge.allow_manual_merge is True
    assert not any(call[0] == "PATCH" and call[1] == "" for call in forge.calls)
    assert forge.prs[0].get("merged") is not True


def test_untested_request_does_not_enable_manual_merge(tmp_path, monkeypatch):
    monkeypatch.setattr(delivery_lane, "LOCK_ROOT", tmp_path / "locks")
    work, origin = repository(tmp_path, "waiting")
    git(work, "checkout", "-q", "-b", "agent/business", "preview")
    business = commit(work, "business.txt", "biz-kept\n", "business")
    git(work, "push", "-q", "origin", "agent/business")
    preview = git(origin, "rev-parse", "refs/heads/preview").stdout.strip()
    forge = Forge(origin)
    forge.allow_manual_merge = False
    forge.prs.append({
        "number": 35, "draft": False, "state": "open", "title": "feature",
        "head": {"sha": business, "ref": "agent/business"},
        "base": {"ref": "preview", "sha": preview},
    })
    coordinator(tmp_path, origin, forge).tick()
    assert forge.allow_manual_merge is False
    assert not any(call[0] == "PATCH" and call[1] == "" for call in forge.calls)
    assert not any(call[0] == "POST" and str(call[1]).endswith("/merge") for call in forge.calls)


def _main_request(tmp_path, name):
    work, origin = repository(tmp_path, name)
    git(work, "checkout", "-q", "-b", "agent/business", "main")
    business = commit(work, "business.txt", "biz-kept\n", "business")
    git(work, "push", "-q", "origin", "agent/business")
    main = git(origin, "rev-parse", "refs/heads/main").stdout.strip()
    preview = git(origin, "rev-parse", "refs/heads/preview").stdout.strip()
    folder = tmp_path / "calc"
    git(folder, "init", "--bare", "-q")
    git(folder, "fetch", "-q", str(origin), "refs/heads/main:refs/heads/main",
        business + ":refs/heads/head")
    built = load_merge().deterministic_merge(folder, main, business)
    return work, origin, business, main, preview, built


def test_single_runtime_publishes_main_and_leaves_preview(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(delivery_lane, "LOCK_ROOT", tmp_path / "locks")
    _work, origin, business, main, preview, built = _main_request(tmp_path, "single-publish")
    forge = Forge(origin)
    forge.statuses[business] = receipt(business, main, built, repo=tmp_path / "calc")
    forge.prs.append({
        "number": 44, "draft": False, "title": "single baseline",
        "head": {"sha": business, "ref": "agent/business"},
        "base": {"ref": "main", "sha": main},
    })
    coord = coordinator(tmp_path, origin, forge)
    coord._runtime_mode_override = "single"
    coord.tick()
    assert git(origin, "rev-parse", "refs/heads/main").stdout.strip() == built
    assert git(origin, "rev-parse", "refs/heads/preview").stdout.strip() == preview
    assert "published main 44 " + built in capsys.readouterr().out
    assert "published preview" not in capsys.readouterr().out


def test_main_request_without_runtime_mode_does_not_publish(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(delivery_lane, "LOCK_ROOT", tmp_path / "locks")
    _work, origin, business, main, preview, built = _main_request(tmp_path, "legacy-main")
    forge = Forge(origin)
    forge.statuses[business] = receipt(business, main, built, repo=tmp_path / "calc")
    forge.prs.append({
        "number": 44, "draft": False, "title": "single baseline",
        "head": {"sha": business, "ref": "agent/business"},
        "base": {"ref": "main", "sha": main},
    })
    coordinator(tmp_path, origin, forge).tick()
    assert git(origin, "rev-parse", "refs/heads/main").stdout.strip() == main
    assert git(origin, "rev-parse", "refs/heads/preview").stdout.strip() == preview
    assert "published main" not in capsys.readouterr().out


def test_mode_commit_publishes_main_when_the_receipt_binds_current_main(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(delivery_lane, "LOCK_ROOT", tmp_path / "locks")
    work, origin = repository(tmp_path, "mode-switch")
    git(work, "checkout", "-q", "-b", "agent/mode", "main")
    business = commit(work, ".app-init.json",
                      '{"repository":"layho/xz-ti-hunter","runtime_mode":"single"}\n', "mode")
    git(work, "push", "-q", "origin", "agent/mode")
    main = git(origin, "rev-parse", "refs/heads/main").stdout.strip()
    preview = git(origin, "rev-parse", "refs/heads/preview").stdout.strip()
    folder = tmp_path / "calc"
    git(folder, "init", "--bare", "-q")
    git(folder, "fetch", "-q", str(origin), "refs/heads/main:refs/heads/main",
        business + ":refs/heads/head")
    built = load_merge().deterministic_merge(folder, main, business)
    forge = Forge(origin)
    forge.statuses[business] = receipt(business, main, built, repo=tmp_path / "calc")
    forge.prs.append({
        "number": 50, "draft": False, "title": "single baseline",
        "head": {"sha": business, "ref": "agent/mode"},
        "base": {"ref": "main", "sha": main},
    })
    coordinator(tmp_path, origin, forge).tick()
    assert git(origin, "rev-parse", "refs/heads/main").stdout.strip() == built
    assert git(origin, "rev-parse", "refs/heads/preview").stdout.strip() == preview
    assert "published main 50 " + built in capsys.readouterr().out


def test_single_runtime_does_not_retarget_or_publish_a_preview_request(tmp_path, monkeypatch):
    monkeypatch.setattr(delivery_lane, "LOCK_ROOT", tmp_path / "locks")
    work, origin = repository(tmp_path, "skip-preview")
    git(work, "checkout", "-q", "-b", "base-upgrade/" + ("a" * 40), "preview")
    business = commit(work, "business.txt", "upgrade\n", "upgrade")
    git(work, "push", "-q", "origin", "base-upgrade/" + ("a" * 40))
    preview = git(origin, "rev-parse", "refs/heads/preview").stdout.strip()
    main = git(origin, "rev-parse", "refs/heads/main").stdout.strip()
    forge = Forge(origin)
    forge.statuses[business] = receipt(business, preview, "d" * 40, "f" * 40)
    forge.prs.append({
        "number": 39, "draft": False, "title": "chore: upgrade foundation",
        "head": {"sha": business, "ref": "base-upgrade/" + ("a" * 40)},
        "base": {"ref": "preview", "sha": preview},
    })
    coord = coordinator(tmp_path, origin, forge)
    coord._runtime_mode_override = "single"
    coord.tick()
    assert git(origin, "rev-parse", "refs/heads/preview").stdout.strip() == preview
    assert git(origin, "rev-parse", "refs/heads/main").stdout.strip() == main
    assert git(origin, "rev-parse", "refs/heads/base-upgrade/" + ("a" * 40)).stdout.strip() == business
    assert not any(call[0] == "PATCH" for call in forge.calls)


def test_single_runtime_retargets_a_business_preview_request_that_contains_main(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(delivery_lane, "LOCK_ROOT", tmp_path / "locks")
    work, origin = repository(tmp_path, "retarget-main")
    git(work, "checkout", "-q", "-b", "agent/business", "main")
    business = commit(work, "business.txt", "biz-kept\n", "business")
    git(work, "push", "-q", "origin", "agent/business")
    main = git(origin, "rev-parse", "refs/heads/main").stdout.strip()
    preview = git(origin, "rev-parse", "refs/heads/preview").stdout.strip()
    forge = Forge(origin)
    forge.prs.append({
        "number": 47, "draft": False, "title": "single delivery",
        "head": {"sha": business, "ref": "agent/business"},
        "base": {"ref": "preview", "sha": preview},
    })
    coord = coordinator(tmp_path, origin, forge)
    coord._runtime_mode_override = "single"
    coord.tick()
    assert git(origin, "rev-parse", "refs/heads/main").stdout.strip() == main
    assert git(origin, "rev-parse", "refs/heads/preview").stdout.strip() == preview
    assert git(origin, "rev-parse", "refs/heads/agent/business").stdout.strip() == business
    assert forge.prs[0]["base"]["ref"] == "main"
    assert ("PATCH", "/pulls/47", {"base": "main"}) in forge.calls
    assert "retargeted 47" in capsys.readouterr().out
    assert "published" not in capsys.readouterr().out


def test_single_runtime_leaves_a_preview_request_that_misses_main(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(delivery_lane, "LOCK_ROOT", tmp_path / "locks")
    work, origin = repository(tmp_path, "hold-preview")
    git(work, "checkout", "-q", "-b", "agent/business", "main")
    business = commit(work, "business.txt", "biz-kept\n", "business")
    git(work, "push", "-q", "origin", "agent/business")
    git(work, "checkout", "-q", "main")
    commit(work, "upgrade.txt", "later\n", "later")
    git(work, "push", "-q", "origin", "main")
    main = git(origin, "rev-parse", "refs/heads/main").stdout.strip()
    preview = git(origin, "rev-parse", "refs/heads/preview").stdout.strip()
    forge = Forge(origin)
    forge.prs.append({
        "number": 3, "draft": False, "title": "older business",
        "head": {"sha": business, "ref": "agent/business"},
        "base": {"ref": "preview", "sha": preview},
    })
    coord = coordinator(tmp_path, origin, forge)
    coord._runtime_mode_override = "single"
    coord.tick()
    assert git(origin, "rev-parse", "refs/heads/main").stdout.strip() == main
    assert git(origin, "rev-parse", "refs/heads/preview").stdout.strip() == preview
    assert git(origin, "rev-parse", "refs/heads/agent/business").stdout.strip() == business
    assert forge.prs[0]["base"]["ref"] == "preview"
    assert not any(call[0] == "PATCH" for call in forge.calls)
    assert "retargeted" not in capsys.readouterr().out
    assert "published" not in capsys.readouterr().out


def test_bridge_checkout_grant_is_limited_to_a_private_main_checkout(tmp_path, monkeypatch):
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    parent = tmp_path / "app-init"
    checkout = parent / "layho--example"
    checkout.mkdir(parents=True)
    checkout.chmod(0o700)
    parent.chmod(0o700)
    meta = checkout / ".app-init.json"
    meta.write_text("{}\n")
    meta.chmod(0o600)
    calls = []

    def run(args, **_kwargs):
        calls.append(args)
        if args[0] == "/bin/ls":
            return subprocess.CompletedProcess(args, 0, stdout="")
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(app_coordinator.subprocess, "run", run)
    app_coordinator.grant_bridge_checkout(checkout)
    granted = [args for args in calls if args[:2] == ["/bin/chmod", "+a"]]
    assert ["user:_basepreview allow search", str(parent)] == [granted[0][2], granted[0][3]]
    assert ["user:_basepreview allow search", str(checkout)] == [granted[1][2], granted[1][3]]
    assert ["user:_basepreview allow read", str(meta)] == [granted[2][2], granted[2][3]]
    assert len(granted) == 3

    calls.clear()

    def listed(args, **_kwargs):
        calls.append(args)
        if args[0] == "/bin/ls":
            right = "read" if str(meta) == args[-1] else "search"
            return subprocess.CompletedProcess(args, 0, stdout=" 0: user:_basepreview allow " + right + "\n")
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(app_coordinator.subprocess, "run", listed)
    app_coordinator.grant_bridge_checkout(checkout)
    assert not any(args[:2] == ["/bin/chmod", "+a"] for args in calls)

    open_checkout = tmp_path / "app-init" / "already-open"
    open_checkout.mkdir()
    open_checkout.chmod(0o755)
    open_meta = open_checkout / ".app-init.json"
    open_meta.write_text("{}\n")
    open_meta.chmod(0o644)
    parent.chmod(0o755)
    calls.clear()
    monkeypatch.setattr(app_coordinator.subprocess, "run", run)
    app_coordinator.grant_bridge_checkout(open_checkout)
    assert calls == []

    linked = tmp_path / "app-init" / "linked"
    linked.symlink_to(checkout)
    calls.clear()
    app_coordinator.grant_bridge_checkout(linked)
    assert calls == []
    assert app_coordinator.bridge_search_blocked(0o700) is True
    assert app_coordinator.bridge_search_blocked(0o750) is False
    assert app_coordinator.bridge_read_blocked(0o600) is True
    assert app_coordinator.bridge_read_blocked(0o644) is False
    assert app_coordinator._bridge_ace_present(" 0: user:_basepreview allow readattr\n", "read") is False


def test_installed_single_publishes_main_without_a_preview_ref(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(delivery_lane, "LOCK_ROOT", tmp_path / "locks")
    _work, origin, business, main, _preview, built = _main_request(tmp_path, "no-preview-ref")
    git(origin, "update-ref", "-d", "refs/heads/preview")
    forge = Forge(origin)
    forge.statuses[business] = receipt(business, main, built, repo=tmp_path / "calc")
    forge.prs.append({
        "number": 44, "draft": False, "title": "single baseline",
        "head": {"sha": business, "ref": "agent/business"},
        "base": {"ref": "main", "sha": main},
    })
    coord = coordinator(tmp_path, origin, forge)
    coord._runtime_mode_override = "single"
    coord.tick()
    assert git(origin, "rev-parse", "refs/heads/main").stdout.strip() == built
    assert "published main 44 " + built in capsys.readouterr().out
    assert git(origin, "rev-parse", "refs/heads/preview", check=False).returncode != 0


def _overlay_tree(tmp_path):
    checkout = tmp_path / "app"
    site = checkout / ".venv" / "lib" / "python3.14" / "site-packages"
    site.mkdir(parents=True)
    sources = {rel: (b"# " + rel.encode() + b"\n") for rel in app_coordinator.PAGE_MODULES}
    return checkout, site, sources


def test_page_overlay_accepts_an_in_checkout_venv_symlink(tmp_path):
    checkout = tmp_path / "app"
    target = checkout / ".venvs" / "py"
    site = target / "lib" / "python3.14" / "site-packages"
    site.mkdir(parents=True)
    os.symlink(".venvs/py", checkout / ".venv")
    (site / "sitecustomize.py").write_text(app_coordinator._SITECUSTOMIZE, encoding="utf-8")
    sources = {rel: (b"# " + rel.encode() + b"\n") for rel in app_coordinator.PAGE_MODULES}
    status = app_coordinator.write_page_overlay(
        checkout, sources,
        overlay_dir=checkout / ".venv" / "foundation-page-overlay",
        sitecustomize=checkout / ".venv" / "lib" / "python3.14" / "site-packages" / "sitecustomize.py")
    assert status == "updated"
    assert (target / "foundation-page-overlay" / "app" / "pr_tracking.py").read_bytes() == sources["app/pr_tracking.py"]
    assert (target / "foundation-page-overlay" / "checkout-root").read_text(encoding="utf-8") == str(checkout.resolve()) + "\n"
    assert (site / "foundation-page-overlay.pth").read_text(encoding="utf-8") == app_coordinator._PTH
    assert "# foundation-page-overlay" in (site / "foundation_page_overlay.py").read_text(encoding="utf-8")
    assert not (site / "sitecustomize.py").exists()
    assert not (checkout / "app").exists()


def test_page_overlay_rejects_a_venv_outside_the_checkout(tmp_path):
    checkout = tmp_path / "app"
    checkout.mkdir()
    outside = tmp_path / "outside"
    site = outside / "lib" / "python3.14" / "site-packages"
    site.mkdir(parents=True)
    os.symlink(outside, checkout / ".venv")
    sources = {rel: b"# x\n" for rel in app_coordinator.PAGE_MODULES}
    with pytest.raises(ValueError, match="page overlay"):
        app_coordinator.write_page_overlay(
            checkout, sources,
            overlay_dir=checkout / ".venv" / "foundation-page-overlay",
            sitecustomize=site / "sitecustomize.py")
    assert not (outside / "foundation-page-overlay").exists()
    assert not (site / "sitecustomize.py").exists()
    assert not (site / "foundation_page_overlay.py").exists()
    assert not (site / "foundation-page-overlay.pth").exists()


def test_page_overlay_leaves_a_foreign_sitecustomize(tmp_path):
    checkout, site, sources = _overlay_tree(tmp_path)
    foreign = site / "sitecustomize.py"
    foreign.write_text("print('kept')\n", encoding="utf-8")
    status = app_coordinator.write_page_overlay(
        checkout, sources,
        overlay_dir=checkout / ".venv" / "foundation-page-overlay",
        sitecustomize=foreign)
    assert status == "updated"
    assert foreign.read_text(encoding="utf-8") == "print('kept')\n"
    assert (site / "foundation-page-overlay.pth").read_text(encoding="utf-8") == app_coordinator._PTH
    assert "app.main" not in app_coordinator.PAGE_MODULES
    assert "app/operations.py" not in app_coordinator.PAGE_MODULES


def test_page_overlay_leaves_a_foreign_import_hook(tmp_path):
    checkout, site, sources = _overlay_tree(tmp_path)
    foreign = site / "foundation_page_overlay.py"
    foreign.write_text("print('kept')\n", encoding="utf-8")
    status = app_coordinator.write_page_overlay(
        checkout, sources,
        overlay_dir=checkout / ".venv" / "foundation-page-overlay",
        sitecustomize=site / "sitecustomize.py")
    assert status == "foreign"
    assert foreign.read_text(encoding="utf-8") == "print('kept')\n"
    assert not (site / "foundation-page-overlay.pth").exists()


def test_page_overlay_is_idempotent_and_inert_under_pytest(tmp_path):
    import runpy
    import sys
    checkout, site, sources = _overlay_tree(tmp_path)
    overlay = checkout / ".venv" / "foundation-page-overlay"
    anchor = site / "sitecustomize.py"
    custom = site / "foundation_page_overlay.py"
    assert app_coordinator.write_page_overlay(
        checkout, sources, overlay_dir=overlay, sitecustomize=anchor) == "updated"
    assert app_coordinator.write_page_overlay(
        checkout, sources, overlay_dir=overlay, sitecustomize=anchor) == "unchanged"
    assert (site / "foundation-page-overlay.pth").read_text(encoding="utf-8") == app_coordinator._PTH
    assert (overlay / "app" / "pr_tracking.py").read_bytes() == sources["app/pr_tracking.py"]
    before = list(sys.meta_path)
    previous = os.environ.get("PYTEST_CURRENT_TEST")
    argv = sys.argv
    try:
        os.environ["PYTEST_CURRENT_TEST"] = "overlay"
        sys.modules.pop("sitecustomize", None)
        runpy.run_path(str(custom), run_name="sitecustomize")
        assert sys.meta_path == before
        os.environ.pop("PYTEST_CURRENT_TEST", None)
        sys.argv = ["uvicorn"]
        assert "PYTEST_CURRENT_TEST" not in os.environ
        assert all("pytest" not in arg for arg in sys.argv)
        scope = {"__file__": str(custom), "__name__": "overlay"}
        exec(compile(custom.read_text(encoding="utf-8"), str(custom), "exec"), scope)
        assert os.path.isdir(scope["_ROOT"]), scope["_ROOT"]
        finder = next(item for item in sys.meta_path if type(item).__name__ == "_Finder")
        assert finder.find_spec("app.main", None) is None
        spec = finder.find_spec("app.pr_tracking", None)
        assert spec is not None and spec.origin.endswith("app/pr_tracking.py")
        root_spec = finder.find_spec("app.application_root", None)
        assert root_spec is not None and root_spec.origin.endswith("app/application_root.py")
        assert finder.find_spec("app.operations", None) is None
        sys.argv = ["/tmp/pytest/__main__.py", "-q", "--tb=no"]
        assert finder.find_spec("app.pr_tracking", None) is None
        os.environ["PYTEST_CURRENT_TEST"] = "host-gate"
        sys.argv = ["uvicorn"]
        assert finder.find_spec("app.pr_tracking", None) is None
        os.environ.pop("PYTEST_CURRENT_TEST", None)
        assert finder.find_spec("app.pr_tracking", None) is not None
    finally:
        sys.argv = argv
        sys.meta_path[:] = before
        if previous is None:
            os.environ.pop("PYTEST_CURRENT_TEST", None)
        else:
            os.environ["PYTEST_CURRENT_TEST"] = previous
        sys.modules.pop("sitecustomize", None)
        sys.modules.pop("sitecustomize_overlay", None)
        sys.modules.pop("foundation_page_overlay", None)


def test_pth_hook_installs_the_finder(tmp_path):
    import site
    import sys
    checkout, site_dir, sources = _overlay_tree(tmp_path)
    overlay = checkout / ".venv" / "foundation-page-overlay"
    assert app_coordinator.write_page_overlay(
        checkout, sources, overlay_dir=overlay,
        sitecustomize=site_dir / "sitecustomize.py") == "updated"
    before = list(sys.meta_path)
    previous = os.environ.get("PYTEST_CURRENT_TEST")
    argv = sys.argv
    sys.modules.pop("foundation_page_overlay", None)
    sys.path.insert(0, str(site_dir))
    try:
        os.environ.pop("PYTEST_CURRENT_TEST", None)
        sys.argv = ["uvicorn"]
        site.addpackage(str(site_dir), "foundation-page-overlay.pth", set())
        finder = next(item for item in sys.meta_path if type(item).__name__ == "_Finder")
        spec = finder.find_spec("app.pr_tracking", None)
        assert spec is not None and spec.origin.endswith("app/pr_tracking.py")
        root_spec = finder.find_spec("app.application_root", None)
        assert root_spec is not None and root_spec.origin.endswith("app/application_root.py")
        assert finder.find_spec("app.operations", None) is None
        assert finder.find_spec("app.main", None) is None
    finally:
        sys.argv = argv
        sys.meta_path[:] = before
        if str(site_dir) in sys.path:
            sys.path.remove(str(site_dir))
        sys.modules.pop("foundation_page_overlay", None)
        if previous is None:
            os.environ.pop("PYTEST_CURRENT_TEST", None)
        else:
            os.environ["PYTEST_CURRENT_TEST"] = previous


_PREVIOUS_DELIVERY = b"""
def with_execution(feedback, execution):
    return feedback

def timeline(feedback, prs=None):
    return {"steps": [{"key": "deployed", "state": "complete"},
                      {"key": "accepted", "state": "pending"}],
            "current_stage": "published"}

def chain_surface(delivery):
    return {"phase_text": "old-overlay", "next_trigger_label": "wait"}
"""

_PREVIOUS_TASKS = b"""
def unified_tasks(issue_tasks, tracking, executions=None):
    return []
"""


def _module_name(rel):
    return rel.removesuffix(".py").replace("/", ".")


def _package_attr(name):
    parent_name, _, child = name.rpartition(".")
    if not parent_name or parent_name not in sys.modules:
        return None, None
    return sys.modules[parent_name], child


def _use_overlay(tmp_path, sources):
    """Install the real .pth hook and yield the overlay directory.

    Pytest hides the hook. The caller imports after entering this context,
    with PYTEST_CURRENT_TEST unset and argv shaped like the web process.
    ``from app import pr_tracking`` returns the package attribute, so restoring
    only ``sys.modules`` would leave later tests bound to this overlay.
    """
    import site
    checkout, site_dir, _ignored = _overlay_tree(tmp_path)
    overlay = checkout / ".venv" / "foundation-page-overlay"
    assert app_coordinator.write_page_overlay(
        checkout, sources, overlay_dir=overlay,
        sitecustomize=site_dir / "sitecustomize.py") == "updated"
    before = list(sys.meta_path)
    previous = os.environ.get("PYTEST_CURRENT_TEST")
    argv = list(sys.argv)
    names = [_module_name(rel) for rel in app_coordinator.PAGE_MODULES]
    names.append("foundation_page_overlay")
    saved = {name: sys.modules.pop(name, None) for name in names}
    attrs = {}
    for name in names:
        parent, child = _package_attr(name)
        if parent is not None and hasattr(parent, child):
            attrs[name] = getattr(parent, child)
            delattr(parent, child)
    sys.path.insert(0, str(site_dir))
    try:
        os.environ.pop("PYTEST_CURRENT_TEST", None)
        sys.argv = ["uvicorn", "app.main:app"]
        # A finder already installed by this interpreter would answer after the
        # temporary overlay file is removed. Only the hook under test is active.
        sys.meta_path[:] = [item for item in before if type(item).__name__ != "_Finder"]
        site.addpackage(str(site_dir), "foundation-page-overlay.pth", set())
        yield overlay
    finally:
        sys.argv[:] = argv
        sys.meta_path[:] = before
        if str(site_dir) in sys.path:
            sys.path.remove(str(site_dir))
        for name, module in saved.items():
            if module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module
            parent, child = _package_attr(name)
            if parent is None:
                continue
            if name in attrs:
                setattr(parent, child, attrs[name])
            elif hasattr(parent, child):
                delattr(parent, child)
        if previous is None:
            os.environ.pop("PYTEST_CURRENT_TEST", None)
        else:
            os.environ["PYTEST_CURRENT_TEST"] = previous


def _overlay_file(overlay, module):
    origin = Path(module.__file__).resolve()
    assert overlay.resolve() in origin.parents, origin
    return origin


def test_new_checkout_serves_feedback_on_the_previous_overlay(tmp_path):
    """A current checkout must keep serving when the overlay is one generation behind."""
    import importlib
    from app.page_contract import feedback_overlay_smoke
    sources = {rel: b"# previous overlay\n" for rel in app_coordinator.PAGE_MODULES}
    sources["app/feedback_delivery.py"] = _PREVIOUS_DELIVERY
    sources["app/development_tasks.py"] = _PREVIOUS_TASKS
    sources["app/agent_branch_link.py"] = b"def task_id(value):\n    return None\n"
    for overlay in _use_overlay(tmp_path, sources):
        delivery = importlib.import_module("app.feedback_delivery")
        tasks = importlib.import_module("app.development_tasks")
        _overlay_file(overlay, delivery)
        _overlay_file(overlay, tasks)
        with pytest.raises(AttributeError):
            delivery.present_single_runtime({}, "single")
        with pytest.raises(TypeError):
            delivery.chain_surface({}, runtime="single")
        with pytest.raises(TypeError):
            tasks.unified_tasks([], {"prs": []}, {}, runtime="single")
        shown = feedback_overlay_smoke("single")
        assert shown["phase_text"] == "old-overlay"
        assert shown["steps"][0]["key"] == "deployed"


def test_previous_checkout_serves_feedback_on_the_current_overlay(tmp_path):
    """A previous checkout calls the overlay without the runtime keyword."""
    import importlib
    repo = Path(__file__).resolve().parents[1]
    sources = {rel: (repo / rel).read_bytes() for rel in app_coordinator.PAGE_MODULES}
    for overlay in _use_overlay(tmp_path, sources):
        delivery = importlib.import_module("app.feedback_delivery")
        tasks = importlib.import_module("app.development_tasks")
        link = importlib.import_module("app.agent_branch_link")
        _overlay_file(overlay, delivery)
        _overlay_file(overlay, tasks)
        _overlay_file(overlay, link)
        surface = delivery.chain_surface({
            "steps": [{"key": "deployed", "state": "complete"},
                      {"key": "accepted", "state": "pending"}],
            "current_stage": "published"})
        assert surface["phase_text"] == "已部署，等待用户验收"
        assert tasks.unified_tasks([], {"prs": []}, {}) == []
        linked = delivery.with_execution(
            {"github_issue_number": 1}, {"execution": 1, "task": "probe"})
        assert linked["agent_task"] == "probe"
        timed = delivery.timeline(linked, [])
        assert isinstance(timed.get("steps"), list)
        from app.page_contract import feedback_overlay_smoke
        assert feedback_overlay_smoke("")["steps"]


def test_overlay_import_uses_the_overlay_when_the_checkout_lacks_the_module(tmp_path):
    import importlib
    import app
    repo = Path(__file__).resolve().parents[1]
    sources = {rel: (repo / rel).read_bytes() for rel in app_coordinator.PAGE_MODULES}
    for overlay in _use_overlay(tmp_path, sources):
        empty = tmp_path / "old-checkout" / "app"
        empty.mkdir(parents=True)
        (empty / "__init__.py").write_text("", encoding="utf-8")
        saved_path = list(app.__path__)
        try:
            app.__path__ = [str(empty)]
            sys.modules.pop("app.agent_branch_link", None)
            loaded = importlib.import_module("app.agent_branch_link")
            assert _overlay_file(overlay, loaded)
            (overlay / "app" / "agent_branch_link.py").unlink()
            sys.modules.pop("app.agent_branch_link", None)
            with pytest.raises(ImportError):
                importlib.import_module("app.agent_branch_link")
        finally:
            app.__path__ = saved_path


def _copied_python(repo):
    import ast
    tree = ast.parse((repo / "deploy/app-init/app_init.py").read_text(encoding="utf-8"))
    function = next(node for node in tree.body
                    if isinstance(node, ast.FunctionDef) and node.name == "copy_foundation")
    literals = []
    packages = []
    for node in function.body:
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.List):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "paths":
                    literals = [elt.value for elt in node.value.elts
                                if isinstance(elt, ast.Constant) and isinstance(elt.value, str)]
        if isinstance(node, ast.For) and isinstance(node.iter, ast.Tuple):
            values = [elt.value for elt in node.iter.elts
                      if isinstance(elt, ast.Constant) and isinstance(elt.value, str)]
            if values and all(value.startswith("app/control_") for value in values):
                packages = values
    assert "app/page_contract.py" in literals
    assert "app/agent_branch_link.py" in literals
    copied = {name for name in literals if name.endswith(".py")}
    for package in packages:
        copied.update(path.relative_to(repo).as_posix()
                      for path in (repo / package).rglob("*.py") if path.is_file())
    return copied


def _local_imports(repo, relative):
    import ast
    path = repo / relative
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=relative)
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.extend(("absolute", alias.name, None) for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            if node.module in {"app", "scripts", "app_modules"}:
                found.extend(("absolute", node.module + "." + alias.name, None) for alias in node.names)
            else:
                found.append(("absolute", node.module, None))
        elif isinstance(node, ast.ImportFrom) and node.level:
            base = path.parent
            for _ in range(node.level - 1):
                base = base.parent
            if node.module:
                found.append(("relative", None, base.joinpath(*node.module.split("."))))
            else:
                for alias in node.names:
                    found.append(("relative", None, base / alias.name))
    return found


def test_generated_and_overlay_imports_resolve():
    """Every page-module import is present in the overlay map and the generated copy."""
    repo = Path(__file__).resolve().parents[1]
    copied = _copied_python(repo)
    checked = {"app.", "app_modules.", "scripts.", "deploy.macci.", "deploy.macmini."}
    missing = []
    for relative in sorted(copied):
        for kind, name, target in _local_imports(repo, relative):
            if kind == "absolute":
                if not name.startswith(tuple(checked)):
                    continue
                module = repo.joinpath(*name.split("."))
                if not (module.with_suffix(".py").is_file() or (module / "__init__.py").is_file()):
                    missing.append(f"{relative} -> {name}")
                    continue
                resolved = (module.with_suffix(".py") if module.with_suffix(".py").is_file()
                            else module / "__init__.py")
            else:
                resolved = target.with_suffix(".py") if target.with_suffix(".py").is_file() else target / "__init__.py"
                if not resolved.is_file():
                    missing.append(f"{relative} -> {target.relative_to(repo)}")
                    continue
            included = resolved.relative_to(repo).as_posix()
            if included not in copied:
                missing.append(f"{relative} -> {included}")
    assert missing == []
    page = set(app_coordinator.PAGE_MODULES)
    for rel in page:
        name = _module_name(rel)
        assert f'"{name}"' in app_coordinator._SITECUSTOMIZE
        for kind, imported, target in _local_imports(repo, rel):
            if kind == "relative":
                resolved = target.with_suffix(".py") if target.with_suffix(".py").is_file() else target / "__init__.py"
            else:
                if not imported.startswith("app.") and not imported.startswith("scripts."):
                    continue
                module = repo.joinpath(*imported.split("."))
                resolved = module.with_suffix(".py") if module.with_suffix(".py").is_file() else module / "__init__.py"
            assert resolved.is_file(), f"{rel} -> {resolved}"
            included = resolved.relative_to(repo).as_posix()
            if included in page:
                assert f'"{_module_name(included)}"' in app_coordinator._SITECUSTOMIZE
    assert "app/page_contract.py" not in app_coordinator.PAGE_MODULES
    assert "app/main.py" not in app_coordinator.PAGE_MODULES


def test_deploy_health_sees_the_feedback_contract_not_only_401():
    """The status-code probe never enters the feedback route."""
    repo = Path(__file__).resolve().parents[1]
    script = (repo / "deploy/macmini/manage.sh").read_text(encoding="utf-8")
    health_once = script.split("health_once() {", 1)[1].split("\nhealth() {", 1)[0]
    assert "/api/v1/feedback" in health_once
    assert '= "401"' in health_once
    assert "page_contract" not in health_once
    source = (repo / "app/main.py").read_text(encoding="utf-8")
    route = source.split("def list_feedback", 1)[1].split("\ndef ", 1)[0]
    assert "page_contract.apply_feedback_surface" in route
    assert "Depends(authorize)" in source.split("def list_feedback", 1)[0][-400:]
    created_database = "DATABASE_URL" not in os.environ
    os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")
    try:
        from app import main
        assert main.health() == {"status": "ok"}
        original = main.page_contract.feedback_overlay_smoke

        def broken(runtime=""):
            raise AttributeError("present_single_runtime")

        main.page_contract.feedback_overlay_smoke = broken
        try:
            response = main.health()
        finally:
            main.page_contract.feedback_overlay_smoke = original
        assert response.status_code == 503
        assert response.body == b'{"status":"unavailable"}'
    finally:
        if created_database:
            os.environ.pop("DATABASE_URL", None)


def test_application_root_stays_inside_the_checkout(tmp_path):
    from app.application_root import root
    checkout = tmp_path / "checkout"
    module = checkout / "app" / "development_tasks.py"
    module.parent.mkdir(parents=True)
    module.write_text("# resident\n", encoding="utf-8")
    assert root(str(module)) == checkout.resolve()
    overlay = checkout / ".venvs" / "py" / "foundation-page-overlay"
    copied = overlay / "app" / "development_tasks.py"
    copied.parent.mkdir(parents=True)
    copied.write_text("# overlay\n", encoding="utf-8")
    other = tmp_path / "other"
    other.mkdir()
    (other / ".app-init.json").write_text("{}\n", encoding="utf-8")
    (overlay / "checkout-root").write_text(str(other.resolve()) + "\n", encoding="utf-8")
    assert root(str(copied)) == overlay.resolve()
    (overlay / "checkout-root").write_text(str(checkout.resolve()) + "\n", encoding="utf-8")
    assert root(str(copied)) == overlay.resolve()
    (checkout / ".app-init.json").write_text("{}\n", encoding="utf-8")
    assert root(str(copied)) == checkout.resolve()
    assert root(str(overlay / "scripts" / "sync_development_tasks.py")) == checkout.resolve()
    os.symlink(overlay / "checkout-root", overlay / "linked-root")
    (overlay / "checkout-root").unlink()
    os.symlink(overlay / "linked-root", overlay / "checkout-root")
    assert root(str(copied)) == overlay.resolve()
    (overlay / "checkout-root").unlink()
    (overlay / "checkout-root").write_bytes(b"\xff\xfe\n")
    assert root(str(copied)) == overlay.resolve()


def test_overlaid_page_modules_use_the_checkout_logs(tmp_path):
    import importlib.util
    checkout = tmp_path / "app"
    site = checkout / ".venv" / "lib" / "python3.14" / "site-packages"
    site.mkdir(parents=True)
    (checkout / ".app-init.json").write_text('{"repository":"layho/example"}\n', encoding="utf-8")
    repo = Path(__file__).resolve().parents[1]
    sources = {rel: (repo / rel).read_bytes() for rel in app_coordinator.PAGE_MODULES}
    overlay = checkout / ".venv" / "foundation-page-overlay"
    assert app_coordinator.write_page_overlay(
        checkout, sources, overlay_dir=overlay,
        sitecustomize=site / "sitecustomize.py") == "updated"
    assert (overlay / "checkout-root").read_text(encoding="utf-8") == str(checkout.resolve()) + "\n"
    root_spec = importlib.util.spec_from_file_location(
        "overlay_application_root_probe", overlay / "app" / "application_root.py")
    root_mod = importlib.util.module_from_spec(root_spec)
    root_spec.loader.exec_module(root_mod)
    assert root_mod.root(str(overlay / "app" / "pr_tracking.py")) == checkout.resolve()
    assert root_mod.root(str(overlay / "app" / "release_acceptance.py")) == checkout.resolve()
    spec = importlib.util.spec_from_file_location(
        "overlay_development_tasks_probe", overlay / "app" / "development_tasks.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        sys.modules.pop(spec.name, None)
    assert module.CACHE_PATH == checkout.resolve() / "logs" / "development-tasks.json"
    assert module.CACHE_PATH.parent.parent == checkout.resolve()
    acceptance = (overlay / "app" / "release_acceptance.py").read_text(encoding="utf-8")
    assert "Path(__file__).resolve().parents[1]" not in acceptance
    assert '["git", "-C", str(APP_ROOT), "merge-base", "--is-ancestor",' in acceptance
    assert root_mod.root(str(repo / "app" / "development_tasks.py")) == repo.resolve()


def test_web_process_match_requires_uid_checkout_and_uvicorn():
    checkout = "/Users/layho/Projects/app-init/layho--xz-ti-hunter"
    command = checkout + "/.venv/bin/uvicorn app.main:app --host 127.0.0.1"
    assert app_coordinator.web_process_matches("501", command, checkout, 501) is True
    assert app_coordinator.web_process_matches("0", command, checkout, 501) is False
    assert app_coordinator.web_process_matches("501", "uvicorn app.main:app", checkout, 501) is False
    assert app_coordinator.web_process_matches("501", checkout + "/.venv/bin/python other.py", checkout, 501) is False


def test_publish_page_modules_does_not_run_during_pytest(tmp_path, monkeypatch):
    checkout, _site, sources = _overlay_tree(tmp_path)
    token = tmp_path / "token"
    token.write_text("secret\n", encoding="ascii")
    merge = tmp_path / "merge.py"
    merge.write_text("def deterministic_merge(*_args): return None\n", encoding="utf-8")
    coord = app_coordinator.Coordinator(
        "layho/xz-ti-hunter", "http://127.0.0.1:3000", token,
        app_coordinator.load_merge_module(merge))
    calls = {"sources": 0, "restart": 0}
    monkeypatch.setattr(app_coordinator, "_checkouts_for", lambda _repo: [checkout])
    monkeypatch.setattr(coord, "_installed_foundation_sha", lambda: "a" * 40)

    def sources_stub(_installed):
        calls["sources"] += 1
        return sources

    monkeypatch.setattr(coord, "_foundation_page_sources", sources_stub)
    monkeypatch.setattr(
        app_coordinator, "_restart_verified_web",
        lambda _checkout: calls.__setitem__("restart", calls["restart"] + 1))
    previous = os.environ.get("PYTEST_CURRENT_TEST")
    os.environ["PYTEST_CURRENT_TEST"] = "guard"
    try:
        assert coord.publish_page_modules() is None
        assert calls == {"sources": 0, "restart": 0}
        os.environ.pop("PYTEST_CURRENT_TEST", None)
        assert coord.publish_page_modules() is None
        assert calls == {"sources": 1, "restart": 1}
    finally:
        if previous is None:
            os.environ.pop("PYTEST_CURRENT_TEST", None)
        else:
            os.environ["PYTEST_CURRENT_TEST"] = previous
