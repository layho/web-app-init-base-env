"""Per-application delivery queue.

Business pull requests and foundation-upgrade pull requests share one lane.
The lane fast-forwards Preview only to a tested candidate. Main stays where
it is until the existing acceptance action publishes it. A moved Preview or Main
baseline rebuilds the candidate on the pull-request branch and waits for a new
test. A non-fast-forward push is not retried with force. A conflict opens one
preview-demand repair task.
"""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

import delivery_lane

os.environ["TZ"] = "UTC"
time.tzset()

_RECEIPT = re.compile(r"\bhead=([0-9a-f]{40}) base=([0-9a-f]{40}) merge=([0-9a-f]{40})")
_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,160}\Z")
_WIP = re.compile(r"(?i)^(?:wip\s*[:：]|draft\b)")
_PRIORITY = {"record_version": 0, "reconcile_merged": 1, "publish_main": 2,
             "publish_preview": 3, "recover_merge": 4, "retarget_preview": 5, "repair": 6}
_ACT = {"record_version", "reconcile_merged", "publish_main", "publish_preview",
        "recover_merge", "retarget_preview", "repair"}


def load_merge_module(path):
    spec = importlib.util.spec_from_file_location("app_merge_refresh", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _source_digest():
    digest = hashlib.sha256()
    for path in (Path(__file__).resolve(), Path(delivery_lane.__file__).resolve()):
        digest.update(path.read_bytes())
    return digest.digest()


class Coordinator:
    def __init__(self, repository, web, token_file, merge_module, lane=delivery_lane):
        self.repo = repository
        self.web = web.rstrip("/")
        self.token = Path(token_file).read_text(encoding="ascii").strip()
        self.merge = merge_module
        self.lane = lane
        self.api_base = self.web + "/api/v1/repos/" + self.repo
        self.remote = self.web + "/" + self.repo + ".git"

    def api(self, method, path, data=None):
        request = urllib.request.Request(
            self.api_base + path, method=method,
            data=json.dumps(data).encode() if data is not None else None,
            headers={"Authorization": "token " + self.token,
                     "Content-Type": "application/json"})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(request, timeout=20) as reply:
                raw = reply.read()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as error:
            if error.code == 404:
                return None
            raise

    def auth_remote(self):
        if self.remote.startswith("http://"):
            return self.remote.replace("http://", "http://layho:" + self.token + "@", 1)
        return self.remote

    def git(self, args, cwd=None, env=None):
        outer = env if env is not None else {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
        return subprocess.run(["git", *args], cwd=cwd, text=True, capture_output=True,
                              env=outer)

    def _branch(self, name):
        payload = self.api("GET", "/branches/" + name)
        commit = (payload or {}).get("commit") or {}
        value = commit.get("id") or commit.get("sha")
        return value if self.lane.sha(value) else None

    def _receipt(self, head):
        statuses = self.api("GET", f"/commits/{head}/statuses?limit=50") or []
        if not isinstance(statuses, list):
            return None
        for item in sorted(statuses, key=lambda row: row.get("created_at") or "", reverse=True):
            if not isinstance(item, dict):
                continue
            state = item.get("status") or item.get("state")
            if item.get("context") != "delivery-ci/exact-candidate" or state != "success":
                continue
            match = _RECEIPT.search(item.get("description") or "")
            if match and match.group(1) == head:
                return {"head": match.group(1), "base": match.group(2), "merge": match.group(3)}
        return None

    def _fetch(self, commits):
        folder = tempfile.mkdtemp(prefix="app-coordinator-")
        result = self.git(["init", "--bare", "--quiet", folder])
        if result.returncode:
            raise RuntimeError("repository")
        remote = self.auth_remote()
        for ref in ("main", "preview"):
            result = self.git(["--git-dir", folder, "fetch", "-q", remote,
                               f"+refs/heads/{ref}:refs/heads/{ref}"])
            if result.returncode:
                raise RuntimeError("fetch")
        missing = set()
        for commit in commits:
            if not self.lane.sha(commit):
                continue
            result = self.git(["--git-dir", folder, "fetch", "-q", remote,
                               "+" + commit + ":refs/coordinator/" + commit])
            # One unreachable head must not stop Main resume or the other requests.
            if result.returncode:
                missing.add(commit)
                print("deferred fetch " + commit, flush=True)
        return folder, missing

    def _ancestor(self, folder, older, newer):
        result = self.git(["--git-dir", folder, "merge-base", "--is-ancestor", older, newer])
        if result.returncode == 0:
            return True
        if result.returncode == 1:
            return False
        raise RuntimeError("ancestry")

    def _run(self, folder):
        def run(args, env=None):
            return self.git(["--git-dir", folder, *args], env=env)
        return run

    def _decision(self, pr, preview, main, folder):
        head_obj = pr.get("head") or {}
        base_obj = pr.get("base") or {}
        head, ref = head_obj.get("sha"), head_obj.get("ref")
        base_ref = base_obj.get("ref")
        if not self.lane.sha(head) or not isinstance(ref, str) or not _REF.fullmatch(ref):
            return None
        upgrade = ref.startswith("base-upgrade/")
        if base_ref == "main" and not upgrade:
            return None
        if base_ref not in {"preview", "main"}:
            return None
        receipt = self._receipt(head) or {}
        contains_main = self._ancestor(folder, main, head)
        contains_preview = self._ancestor(folder, preview, head)
        preview_contains_head = self._ancestor(folder, head, preview)
        main_contains_head = self._ancestor(folder, head, main)
        computed = ""
        preview_conflict = False
        main_can_fast_forward = False
        if receipt.get("base") == preview and contains_main:
            built = self.merge.deterministic_merge(folder, preview, head)
            if built and self.lane.sha(built):
                computed = built
                main_can_fast_forward = self._ancestor(folder, main, built)
            else:
                preview_conflict = True
        title = pr.get("title") if isinstance(pr.get("title"), str) else ""
        # The installed app keeps its original merge helper. The note decision
        # is on the lane that this refresh already copies.
        try:
            version_due = bool(self.lane.version_due(self._run(folder), head, title))
        except (OSError, ValueError):
            version_due = False
        # This process cannot see the acceptance button. Main publication stays
        # in the existing delivery action that runs only after that button.
        return self.lane.queue_action({
            "policy": "acceptance",
            "preview": preview, "main": main, "head": head,
            "base_ref": base_ref, "upgrade": upgrade,
            "ever_tested": bool(receipt),
            "contains_main": contains_main, "contains_preview": contains_preview,
            "preview_contains_head": preview_contains_head,
            "main_contains_head": main_contains_head,
            "receipt_head": receipt.get("head") or "",
            "receipt_base": receipt.get("base") or "",
            "receipt_merge": receipt.get("merge") or "",
            "computed_merge": computed,
            "preview_conflict": preview_conflict,
            "recovery_conflict": False,
            "main_can_fast_forward": main_can_fast_forward,
            "acceptance_ready": False,
            "version_due": version_due,
            "pr_open": pr.get("state") != "closed" and pr.get("merged") is not True,
        })

    def _push(self, folder, commit, ref):
        return self._push_refs(folder, commit, [ref])

    def _push_refs(self, folder, commit, refs):
        if not self.lane.sha(commit) or not refs or any(not _REF.fullmatch(ref) for ref in refs):
            return False
        args = ["--git-dir", folder, "push"]
        if len(refs) > 1:
            args.append("--atomic")
        args.append(self.auth_remote())
        args.extend(commit + ":refs/heads/" + ref for ref in refs)
        result = self.git(args)
        if result.returncode == 0:
            return True
        # The remote URL embeds the credential. Keep the rejection class only.
        text = (result.stderr or "") + (result.stdout or "")
        kind = "non-fast-forward" if "non-fast-forward" in text or "fetch first" in text else "push rejected"
        print("deferred push " + " ".join(refs) + ": " + kind, flush=True)
        return False

    def _label_id(self):
        rows = self.api("GET", "/labels?limit=50") or []
        if not isinstance(rows, list):
            return None
        for row in rows:
            if isinstance(row, dict) and row.get("name") == "preview-demand" and type(row.get("id")) is int:
                return row["id"]
        return None

    def _repair_open(self, fingerprint):
        marker = "delivery-conflict: " + fingerprint
        for page in range(1, 6):
            rows = self.api("GET", "/issues?state=open&limit=50&page=" + str(page))
            if not isinstance(rows, list):
                return None
            for row in rows:
                body = row.get("body") if isinstance(row, dict) else ""
                if isinstance(body, str) and marker in body.splitlines():
                    return True
            if len(rows) < 50:
                return False
        return None

    def _repair(self, number, preview, main, head, paths):
        fingerprint = self.lane.conflict_fingerprint(self.repo, number, preview, main, head, paths)
        existing = self._repair_open(fingerprint)
        if existing is None or existing:
            print("repair " + str(number) + ": already open or unreadable", flush=True)
            return
        label = self._label_id()
        if label is None:
            print("repair " + str(number) + ": preview-demand label missing", flush=True)
            return
        shown = [path for path in paths if self.lane.plain_path(path)][:20]
        body = "\n".join([
            "delivery-conflict: " + fingerprint,
            "repository: " + self.repo,
            "pull: " + str(number),
            "preview: " + preview,
            "main: " + main,
            "head: " + head,
            "paths:",
            *["- " + path for path in shown],
            "",
            "The delivery queue could not rebuild this candidate because the current Main and Preview baselines conflict with the branch.",
            "Do not force-push. Resolve the conflict on this branch so the exact-candidate test can run again.",
        ])
        created = self.api("POST", "/issues", {
            "title": "delivery conflict on PR #" + str(number),
            "body": body,
            "labels": [label],
        })
        if not isinstance(created, dict) or type(created.get("number")) is not int:
            print("repair " + str(number) + ": create failed", flush=True)
            return
        print("repair " + str(number) + ": issue " + str(created["number"]), flush=True)

    def _strategy_rejected(self, error):
        if not isinstance(error, urllib.error.HTTPError) or error.code not in (400, 405):
            return False
        try:
            raw = error.read()
        except OSError:
            return False
        text = raw.decode("utf-8", "replace") if isinstance(raw, (bytes, bytearray)) else ""
        return "strategy: manually-merged" in text and "not allowed" in text

    def _enable_recorded_merge(self):
        """Turn on recorded merges for a repository that still rejects the style.

        Gitea 1.25 ignores allow_manual_merge unless has_pull_requests is in
        the same body. Autodetect is left unchanged: enabling it can close a
        pull request that has no exact-candidate receipt.
        """
        try:
            updated = self.api("PATCH", "", {
                "allow_manual_merge": True,
                "has_pull_requests": True,
            })
        except urllib.error.HTTPError:
            return False
        return (isinstance(updated, dict) and updated.get("allow_manual_merge") is True
                and updated.get("has_pull_requests") is True
                and updated.get("autodetect_manual_merge") is not True)

    def _record_existing_merge(self, number, preview, head):
        payload = {
            "do": "manually-merged",
            "merge_commit_id": preview,
            "head_commit_id": head,
            "delete_branch_after_merge": False,
        }
        path = "/pulls/" + str(number) + "/merge"
        try:
            return self.api("POST", path, payload)
        except urllib.error.HTTPError as error:
            if not self._strategy_rejected(error):
                raise
            if not self._enable_recorded_merge():
                print("deferred " + str(number) + ": manual merge disabled", flush=True)
                return None
            return self.api("POST", path, payload)

    def _execute(self, action, pr, preview, main, folder):
        number = pr.get("number")
        head = pr["head"]["sha"]
        ref = pr["head"]["ref"]
        if action == "record_version":
            title = pr.get("title") if isinstance(pr.get("title"), str) else ""
            new = self.lane.record_release(self._run(folder), head, title)
            if not self.lane.sha(new) or new == head:
                print("deferred " + str(number) + ": version unchanged", flush=True)
                return
            if self._push(folder, new, ref):
                print("recorded version " + str(number) + " " + new, flush=True)
            return
        if action == "reconcile_merged":
            current = self._branch("preview")
            title = pr.get("title") if isinstance(pr.get("title"), str) else ""
            if current != preview or not self._ancestor(folder, head, preview):
                print("deferred " + str(number) + ": baseline moved", flush=True)
                return
            receipt = self._receipt(head) or {}
            if receipt.get("head") != head or self.lane.version_due(self._run(folder), head, title):
                print("deferred " + str(number) + ": receipt moved", flush=True)
                return
            # Record the merge that already exists. Do not create another commit.
            merged = self._record_existing_merge(number, preview, head)
            closed = isinstance(merged, dict) and (merged.get("merged") is True or merged.get("state") == "closed")
            print(("reconciled " if closed else "deferred ") + str(number), flush=True)
            return
        if action == "retarget_preview":
            updated = self.api("PATCH", "/pulls/" + str(number), {"base": "preview"})
            base = ((updated or {}).get("base") or {}).get("ref")
            print(("retargeted " if base == "preview" else "deferred ") + str(number), flush=True)
            return
        if action == "recover_merge":
            new, paths = self.lane.combine(self._run(folder), head, [main, preview])
            if paths:
                self._repair(number, preview, main, head, paths)
                return
            if new == head:
                receipt = self._receipt(head) or {}
                if receipt.get("base") == preview:
                    return
                new = self.lane.same_tree_commit(
                    self._run(folder), head, "Retest " + preview + " " + main)
                if new == head:
                    return
            if not self._push(folder, new, ref):
                return
            print("rebuilt " + str(number) + " " + new, flush=True)
            return
        if action == "repair":
            self._repair(number, preview, main, head, ["conflict"])
            return
        if action in {"publish_preview", "publish_main"}:
            branch = "preview" if action == "publish_preview" else "main"
            current = self._branch(branch)
            expected = preview if branch == "preview" else main
            if current != expected:
                print("deferred " + str(number) + ": baseline moved", flush=True)
                return
            receipt = self._receipt(head) or {}
            built = self.merge.deterministic_merge(folder, preview, head)
            if built != receipt.get("merge"):
                print("deferred " + str(number) + ": receipt moved", flush=True)
                return
            if not self._ancestor(folder, expected, built):
                print("deferred " + str(number) + ": not a fast-forward", flush=True)
                return
            if self._push_refs(folder, built, [branch]):
                print("published " + branch + " " + str(number) + " " + built, flush=True)

    def _eligible(self, pr):
        if not isinstance(pr, dict) or type(pr.get("number")) is not int or pr.get("number") <= 0:
            return False
        if pr.get("draft") is True or pr.get("state") == "closed" or pr.get("merged") is True:
            return False
        title = pr.get("title") if isinstance(pr.get("title"), str) else ""
        if _WIP.match(title.strip()):
            return False
        return True

    def tick(self):
        held = self.lane.try_lock(self.repo)
        if held is None:
            print("held " + self.repo, flush=True)
            return
        try:
            self._tick_locked()
        finally:
            held.release()

    def _tick_locked(self):
        preview, main = self._branch("preview"), self._branch("main")
        if preview is None or main is None:
            return
        pulls = self.api("GET", "/pulls?state=open&limit=50") or []
        if not isinstance(pulls, list):
            return
        heads = []
        eligible = []
        for pr in pulls:
            if not self._eligible(pr):
                continue
            head = (pr.get("head") or {}).get("sha")
            if self.lane.sha(head):
                heads.append(head)
                eligible.append(pr)
        folder, missing = self._fetch(heads)
        try:
            eligible = [pr for pr in eligible if (pr.get("head") or {}).get("sha") not in missing]
            if not eligible:
                return
            ranked = []
            for pr in eligible:
                try:
                    action = self._decision(pr, preview, main, folder)
                except (RuntimeError, ValueError, OSError):
                    continue
                if action not in _ACT:
                    continue
                ranked.append((_PRIORITY[action], pr["number"], action, pr))
            if not ranked:
                return
            ranked.sort()
            _, _, action, pr = ranked[0]
            self._execute(action, pr, preview, main, folder)
        finally:
            shutil.rmtree(folder, ignore_errors=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--repository", required=True)
    parser.add_argument("--web", default="http://127.0.0.1:3000")
    parser.add_argument("--token-file", type=Path, required=True)
    parser.add_argument("--merge-refresh", type=Path, required=True)
    parser.add_argument("--interval", type=int, default=15)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    stamp = _source_digest()
    coordinator = Coordinator(args.repository, args.web, args.token_file,
                              load_merge_module(args.merge_refresh))
    while True:
        if _source_digest() != stamp:
            os.execv(sys.executable, [sys.executable, *sys.argv])
        try:
            coordinator.tick()
        except Exception as error:
            print("coordinator error: " + type(error).__name__, flush=True)
        if args.once:
            return
        time.sleep(max(5, args.interval))


if __name__ == "__main__":
    main()
