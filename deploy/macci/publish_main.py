"""Release ONLY the exact candidate explicitly accepted on the base website."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
from urllib.error import URLError
from urllib.request import Request, build_opener, ProxyHandler

import merge_preview as m

RECEIPTS = Path.home() / "web-app-init-base-env-preview/logs/release-acceptance"
TITLE = re.compile(r"\[BASE-ACCEPTANCE ([0-9a-f]{40})\]\Z")
MARKER = "[BASE_ACCEPTANCE] "
KEYS = {"schema", "candidate_sha", "expected_main_sha", "version", "test_head",
        "test_base", "tested_merge", "tree"}
SHA_KEYS = KEYS - {"schema", "version"}
# Optional additive record fields (cumulative-acceptance feature list). They
# never change the authorization facts above; unknown keys still fail closed.
OPTIONAL_KEYS = {"features", "features_unavailable"}


TRUSTED_ACCEPTANCE_AUTHORS = frozenset(
    name.strip() for name in os.environ.get("MACCI_TRUSTED_ACCEPTANCE_AUTHORS", "basepreview-web").split(",")
    if name.strip()
) | {m.OWNER}


def _issue_owner(issue):
    login = (issue.get("user") or {}).get("login")
    if login != m.OWNER:
        # Gitea has no author_association. The acceptance request is created by the
        # authenticated Preview web process for the owner session; only that
        # configured service identity is trusted in addition to the owner.
        if not m.gitea_transport() or login not in TRUSTED_ACCEPTANCE_AUTHORS:
            return False
        return True
    # Gitea does not send GitHub's author_association. Transport is not the fixture skip.
    if m.gitea_transport():
        return True
    return issue.get("author_association") == "OWNER"


def _is_pull_request(issue):
    # GitHub omits the key on issues. Gitea sends it as null.
    if m.gitea_transport():
        return bool(issue.get("pull_request"))
    return "pull_request" in issue


def parse(issue):
    match = TITLE.fullmatch(issue.get("title") or "")
    if (not match or issue.get("state") != "open" or _is_pull_request(issue)
            or not _issue_owner(issue)
            or type(issue.get("number")) is not int or issue["number"] <= 0):
        return None
    body = issue.get("body") or ""
    if not body.startswith(MARKER) or "\n" in body:
        return None
    try:
        data = json.loads(body[len(MARKER):])
    except ValueError:
        return None
    if (not isinstance(data, dict)
            or set(data) - OPTIONAL_KEYS != KEYS or type(data["schema"]) is not int
            or data["schema"] != 1 or data["candidate_sha"] != match[1]
            or not all(m.valid(data[k]) for k in SHA_KEYS)
            or not isinstance(data["version"], str)
            or not re.fullmatch(r"\d+\.\d+\.\d+(?:[-+][A-Za-z0-9.-]{1,25})?", data["version"])):
        return None
    return data


def local_receipt(sha, issue):
    if not m.valid(sha):
        return False
    files = []
    try:
        target = m.preview_target()
        if target is None:
            if os.path.lexists(m.PREVIEW_TARGET_CONFIG):
                return False
            path, owner, children = RECEIPTS, os.getuid(), ()
        else:
            path, owner = Path(target["checkout"]), target["service_uid"]
            if path.resolve(strict=True) != path:
                return False
            children = ("logs", "release-acceptance")
        directory = None
        for part in (path, *children):
            directory = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                                dir_fd=directory)
            files.append(directory)
            info = os.fstat(directory)
            if info.st_uid != owner or info.st_mode & 0o022:
                return False
        fd = os.open(sha + ".json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, "r") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != owner or info.st_mode & 0o077
                    or info.st_nlink != 1 or info.st_size > 4096):
                return False
            data = json.loads(stream.read(4097))
        return isinstance(data, dict) and type(data.get("issue")) is int and data["issue"] == issue
    except (OSError, ValueError, TypeError):
        return False
    finally:
        for directory in reversed(files):
            os.close(directory)


def ref(token, name):
    sha = m.branch_commit_sha(m.api(token, "/branches/" + m.branch_name(name)))
    if not m.valid(sha):
        raise ValueError("Invalid ref")
    return sha


def evidence(token, data):
    if m.gitea_transport():
        return m.isolated_publish_evidence(token, data)
    candidate = data["candidate_sha"]
    parents = [data["test_base"], data["test_head"]]
    for sha in (candidate, data["tested_merge"]):
        commit = m.api(token, "/git/commits/" + sha)
        if ([p["sha"] for p in commit["parents"]] != parents
                or commit["tree"]["sha"] != data["tree"]):
            return False
    statuses = m.api(token, "/commits/" + data["test_head"] + "/statuses?per_page=100")
    if not m.tested(statuses, data["test_head"], data["test_base"], data["tested_merge"]):
        return False
    prs = m.all_pages(token, "/commits/" + candidate + "/pulls")
    return any(p.get("merged_at") and p.get("merge_commit_sha") == candidate
               and p.get("base", {}).get("ref") == "preview"
               and p.get("base", {}).get("repo", {}).get("full_name") == m.REPO
               and p.get("head", {}).get("sha") == data["test_head"] for p in prs)


def accepted(token, number):
    issue = m.api(token, f"/issues/{number}")
    data = parse(issue)
    if not data:
        return None
    # The contract fixture has no production deployment receipt. Production Gitea still requires it.
    if m.isolated_drill():
        return data
    if not local_receipt(data["candidate_sha"], number):
        return None
    return data


def ancestor(folder, older, newer):
    try:
        m.git(folder, "merge-base", "--is-ancestor", older, newer)
        return True
    except subprocess.CalledProcessError as exc:
        if exc.returncode == 1:
            return False
        raise


def _delivery_lane():
    try:
        folder = str(Path(__file__).resolve().parents[1] / "app-init")
        if folder not in sys.path:
            sys.path.append(folder)
        return __import__("delivery_lane")
    except (ImportError, OSError, ValueError):
        return None


def _main_action(folder, candidate, preview, current, expected):
    """Same Main decision as every derived application, with the acceptance gate."""
    facts = {
        "policy": "acceptance",
        "preview_contains_candidate": ancestor(folder, candidate, preview),
        "main_contains_candidate": ancestor(folder, candidate, current),
        "acceptance_ready": True,
        "baseline_matches": current == expected,
        "expected_is_ancestor": ancestor(folder, expected, candidate) if current == expected else False,
        "main_can_fast_forward": ancestor(folder, current, candidate),
    }
    lane = _delivery_lane()
    if lane is None:
        if not facts["preview_contains_candidate"]:
            return "wait"
        if facts["main_contains_candidate"]:
            return "acknowledge"
        if not facts["baseline_matches"] or not facts["expected_is_ancestor"]:
            return "supersede"
        return "publish_main"
    return lane.main_publish_action(facts)


def _main_rejected(exc):
    if not isinstance(exc, subprocess.CalledProcessError) or not isinstance(exc.output, str):
        return False
    ref = "refs/heads/" + m.branch_name("main")
    rows = [line.split("\t") for line in exc.output.splitlines() if "\t" in line]
    return (len(rows) == 1 and len(rows[0]) == 3 and rows[0][0] == "!"
            and rows[0][1].endswith(":" + ref)
            and rows[0][2] in ("[rejected] (non-fast-forward)", "[rejected] (fetch first)",
                               "[remote rejected] (pre-receive hook declined)"))


def write_api(token, path, method, payload):
    from runner import gitea_api
    if m.forge_mode() != "github":
        return gitea_api(token, m.ISOLATED_ORIGIN + "/api/v1", "/repos/" + m.active_repo() + path, payload, method)
    request = Request("https://api.github.com/repos/" + m.REPO + path,
                      method=method, data=json.dumps(payload).encode(),
                      headers={"Authorization": "Bearer " + token,
                               "Accept": "application/vnd.github+json",
                               "Content-Type": "application/json",
                               "User-Agent": "macci-main-publish"})
    opener = build_opener(ProxyHandler({}), m.NoRedirect())
    with m.github_open(request, lambda outbound: opener.open(outbound, timeout=20)) as stream:
        return json.load(stream)


def _comment_owner(comment):
    if (comment.get("user") or {}).get("login") != m.OWNER:
        return False
    if m.gitea_transport():
        return True
    return comment.get("author_association") == "OWNER"


def _close_state(reason):
    payload = {"state": "closed"}
    if m.forge_mode() == "github":
        payload["state_reason"] = reason
    return payload


def acknowledge(token, number, candidate, main):
    marker = "[BASE_PUBLISHED] "
    message = marker + json.dumps({"candidate_sha": candidate, "main_sha": main,
                                   "executor": "macci-main-publish"}, sort_keys=True)
    comments = m.all_pages(token, f"/issues/{number}/comments")
    if not any(_comment_owner(c) and c.get("body") == message for c in comments):
        write_api(token, f"/issues/{number}/comments", "POST", {"body": message})
    write_api(token, f"/issues/{number}", "PATCH", _close_state("completed"))


def supersede(token, number, candidate, main):
    """Close a baseline-changed acceptance so the site can authorize again.

    The marker is the only record the web trusts to re-enable acceptance for
    the same running candidate; never close silently."""
    marker = "[BASE_SUPERSEDED] "
    message = marker + json.dumps({"candidate_sha": candidate, "main_sha": main,
                                   "executor": "macci-main-publish"}, sort_keys=True)
    comments = m.all_pages(token, f"/issues/{number}/comments")
    if not any(_comment_owner(c) and c.get("body") == message for c in comments):
        write_api(token, f"/issues/{number}/comments", "POST", {"body": message})
    write_api(token, f"/issues/{number}", "PATCH", _close_state("not_planned"))


def publish_one(token, number, dry_run=False):
    data = accepted(token, number)
    if data is None:
        return False
    candidate, expected = data["candidate_sha"], data["expected_main_sha"]
    current, preview = ref(token, "main"), ref(token, "preview")
    with TemporaryDirectory(prefix="macci-main-") as folder:
        m.git(folder, "init", "--bare")
        m.git(folder, "fetch", "--no-tags", m.remote_url(),
              "refs/heads/" + m.branch_name("main") + ":refs/macci/main",
              "refs/heads/" + m.branch_name("preview") + ":refs/macci/preview")
        if (m.git(folder, "rev-parse", "refs/macci/main") != current
                or m.git(folder, "rev-parse", "refs/macci/preview") != preview):
            return False
        # Also recover if the push succeeded earlier but the receipt update failed.
        action = _main_action(folder, candidate, preview, current, expected)
        if action == "wait":
            return False
        if action == "acknowledge":
            if not dry_run and ref(token, "main") == current and accepted(token, number) == data:
                acknowledge(token, number, candidate, current)
                return True
            return False
        if action == "supersede":
            print(f"Acceptance #{number}: main baseline changed; no release", flush=True)
            # The stale authorization must not silently block the site from a
            # fresh acceptance of the same running candidate.
            supersede(token, number, candidate, current)
            return False
        if action != "publish_main":
            return False
        if not evidence(token, data):
            print(f"Acceptance #{number}: test/PR evidence missing or stale", flush=True)
            return False
        if m.git(folder, "show", "-s", "--format=%T", candidate) != data["tree"]:
            return False
        notes = json.loads(m.git(folder, "show", candidate + ":app/release_notes.json"))
        if notes[0]["version"] != data["version"] or notes[0].get("acceptance_required") is not True:
            return False
        if (accepted(token, number) != data or ref(token, "main") != expected
                or ref(token, "preview") != preview or not evidence(token, data)):
            return False
        if dry_run:
            print(f"Acceptance #{number}: dry run verified {candidate}; no push", flush=True)
            return False
        # Fixed destination, exact accepted commit, never force. A rejected
        # fast-forward supersedes the acceptance instead of retrying forever.
        try:
            m.git(folder, "push", "--porcelain", m.remote_url(),
                  candidate + ":refs/heads/" + m.branch_name("main"))
        except subprocess.CalledProcessError as exc:
            if _main_rejected(exc):
                print(f"Acceptance #{number}: non-fast-forward; no force", flush=True)
                supersede(token, number, candidate, current)
                return False
            raise
        actual = ref(token, "main")
        if actual != candidate:
            print(f"Acceptance #{number}: main changed after push; reconcile next tick", flush=True)
            return True
        print(f"Acceptance #{number}: published main {actual}", flush=True)
        acknowledge(token, number, candidate, actual)
        return True


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    try:
        # The preview coordinator fetches through the same proxy. Skip this
        # tick instead of starting a second full pack.
        with (m.ROOT / "preview-merge.lock").open("a") as preview_lock:
            try:
                fcntl.flock(preview_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return 0
            # Network git is its own session. This handler reaps it when
            # launchd stops the publisher; otherwise the push outlives the job.
            previous = signal.signal(signal.SIGTERM, m._stop_for_runner)
            try:
                return _publish_locked(args)
            finally:
                signal.signal(signal.SIGTERM, previous)
    except (OSError, URLError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        print(f"Main publisher blocked: {m.failure_detail(exc)}", flush=True)
        return 1


def _publish_locked(args):
    if m.forge_mode() == "github":
        raise ValueError("Gitea forge configuration is required")
    token = m.read_token()
    with (m.ROOT / "main-publish.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0
        issues = m.all_pages(token, "/issues?state=open&sort=created&direction=asc")
        for issue in issues:
            if parse(issue) is None:
                continue
            number = issue["number"]
            try:
                if publish_one(token, number, args.dry_run):
                    return 0
            except (OSError, URLError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
                print(f"Acceptance #{number}: blocked: {m.failure_detail(exc)}", flush=True)
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
