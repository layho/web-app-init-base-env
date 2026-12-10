"""Per-application tested-candidate coordinator.

Only advances an initialized application's main/preview branches to a
deterministic merge whose exact head/base pair has a successful
delivery-ci/exact-candidate receipt. The repository and token are fixed by
the installed service, never by browser input.
"""
import argparse
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
import urllib.error
import urllib.request

os.environ["TZ"] = "UTC"
time.tzset()


def load_merge_module(path):
    spec = importlib.util.spec_from_file_location("app_merge_refresh", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Coordinator:
    def __init__(self, repository, web, token_file, merge_module):
        self.repo = repository
        self.web = web.rstrip("/")
        self.token = Path(token_file).read_text(encoding="ascii").strip()
        self.merge = merge_module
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

    def git(self, args, cwd=None):
        return subprocess.run(["git", *args], cwd=cwd, text=True, capture_output=True,
                              env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})

    def candidate(self, pr, base):
        head = pr["head"]["sha"]
        statuses = self.api("GET", f"/commits/{head}/statuses?per_page=100") or []
        for item in sorted(statuses, key=lambda row: row.get("created_at") or "", reverse=True):
            if item.get("context") != "delivery-ci/exact-candidate" or item.get("status") != "success":
                continue
            match = re.search(r"\bhead=([0-9a-f]{40}) base=([0-9a-f]{40}) merge=([0-9a-f]{40})",
                              item.get("description") or "")
            if match and match.group(1) == head and match.group(2) == base:
                return match.group(3)
        return None

    def integrate(self, pr, receipt_merge):
        head = pr["head"]["sha"]
        with tempfile.TemporaryDirectory(prefix="app-coordinator-") as folder:
            result = self.git(["init", "--bare", folder])
            if result.returncode:
                return False, result.stderr
            remote = self.auth_remote()
            for ref in ("main", "preview"):
                result = self.git(["--git-dir", folder, "fetch", "-q", remote,
                                   f"+refs/heads/{ref}:refs/heads/{ref}"])
                if result.returncode:
                    return False, result.stderr
            result = self.git(["--git-dir", folder, "fetch", "-q", remote,
                               f"+{head}:refs/coordinator/head"])
            if result.returncode:
                return False, result.stderr
            preview = self.git(["--git-dir", folder, "rev-parse", "preview"]).stdout.strip()
            candidate = self.merge.deterministic_merge(folder, preview, head)
            if not candidate:
                return False, "exact candidate does not merge cleanly"
            if candidate != receipt_merge:
                return False, "computed candidate differs from the tested receipt"
            result = self.git(["--git-dir", folder, "merge-base", "--is-ancestor", preview, candidate])
            if result.returncode:
                return False, "candidate is not descended from current preview"
            for branch in ("preview", "main"):
                result = self.git(["--git-dir", folder, "push", remote,
                                   candidate + ":refs/heads/" + branch])
                if result.returncode:
                    return False, result.stderr
        return True, candidate

    def tick(self):
        preview = self.api("GET", "/branches/preview")
        if not preview:
            return
        base = preview["commit"]["id"]
        pulls = self.api("GET", "/pulls?state=open&limit=20") or []
        for pr in sorted(pulls, key=lambda row: row.get("number", 0)):
            if (pr.get("base") or {}).get("ref") != "preview":
                continue
            receipt = self.candidate(pr, base)
            if not receipt:
                continue
            ok, detail = self.integrate(pr, receipt)
            print(("integrated " if ok else "deferred ") + str(pr["number"]) + ": " + str(detail),
                  flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--repository", required=True)
    parser.add_argument("--web", default="http://127.0.0.1:3000")
    parser.add_argument("--token-file", type=Path, required=True)
    parser.add_argument("--merge-refresh", type=Path, required=True)
    parser.add_argument("--interval", type=int, default=15)
    args = parser.parse_args()
    coordinator = Coordinator(args.repository, args.web, args.token_file,
                              load_merge_module(args.merge_refresh))
    while True:
        try:
            coordinator.tick()
        except Exception as error:
            print("coordinator error: " + type(error).__name__ + ": " + str(error), flush=True)
        time.sleep(max(5, args.interval))


if __name__ == "__main__":
    main()
