"""Read-only evidence for base PRs; never expose raw MacCI logs or tokens."""
from collections import deque
from datetime import datetime, timezone
import base64
import json
import os
from pathlib import Path
import re
import stat
from tempfile import NamedTemporaryFile

from . import operations
from .application_root import root as application_root

APP_ROOT = application_root(__file__)
CACHE = APP_ROOT / "logs" / "pr-tracking.json"
LOG_ROOT = Path.home() / ".local/share/macmini-pr-tests"
REPO = "layho/web-app-init-base-env"
METADATA = APP_ROOT / ".app-init.json"
REPOSITORY = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z")
CONTEXT = "macmini/isolated-tests-v1"
SHA = re.compile(r"[0-9a-f]{40}\Z")
VERSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9.+-]{0,39}\Z")
STATUS = re.compile(r"base=([0-9a-f]{40}) merge=([0-9a-f]{40}|unknown) ([a-z-]+)\Z")
PHASES = {"pending", "passed", "setup-failed", "fetch-failed", "context-failed",
          "dependencies-failed", "pytest-failed", "compile-failed", "frontend-failed",
          "test-failed", "ref-changed"}
COUNT = re.compile(r"(\d+) (passed|failed|skipped|errors?|xfailed|xpassed|deselected|warnings?)")


def valid_repository(repo):
    """Reject relative/dot GitHub repository segments before using a repo ref."""
    return (isinstance(repo, str) and len(repo) <= 200
            and REPOSITORY.fullmatch(repo) is not None
            and all(segment not in {".", ".."} for segment in repo.split("/")))


def target():
    """Resolve only the current installation's own repository.

    An app cannot query other repositories through a browser-supplied argument.
    Base preview uses its known static repository; generated apps use the
    installer-signed local metadata and their configured public origin.
    """
    if os.getenv("APP_BASE_PREVIEW") == "1":
        return (REPO, "preview") if os.getenv("APP_PUBLIC_ORIGIN") == "https://base.layho.com" else None
    try:
        obj = json.loads(METADATA.read_text(encoding="utf-8"))
        repo, domain = obj["repository"], obj["domain"]
        if (not isinstance(obj, dict) or not isinstance(repo, str)
                or not valid_repository(repo) or not isinstance(domain, str)
                or not re.fullmatch(r"[a-z0-9.-]{3,253}", domain)
                or not isinstance(obj.get("environments", {}), dict)):
            return None
        branch = os.getenv("TRACK_BRANCH", "main")
        if branch == "preview":
            # A recorded preview block must match the derived hostname. An
            # installation from before that block existed uses the same
            # derivation and still has to present that public origin.
            if domain.startswith(("pre-", "pre.")):
                return None
            derived = "pre-" + domain
            recorded = obj.get("environments")
            if recorded is None:
                domain = derived
            else:
                preview = recorded.get("preview", {}) if isinstance(recorded, dict) else None
                if (not isinstance(preview, dict) or preview.get("domain") != derived
                        or preview.get("public_origin") != "https://" + derived):
                    return None
                domain = derived
        elif branch != "main":
            return None
        return (repo, branch) if os.getenv("APP_PUBLIC_ORIGIN") == "https://" + domain else None
    except (OSError, ValueError, TypeError, KeyError):
        return None


def enabled():
    return target() is not None


def forge_web_root():
    from app import release_acceptance
    base = release_acceptance.forge_base().rstrip("/")
    if base == "https://api.github.com":
        return "https://github.com/"
    if base.endswith("/api/v1"):
        return base[:-len("/api/v1")].rstrip("/") + "/"
    return base.rstrip("/") + "/"


def sanitize_snapshot(data):
    """Drop cached rows that belong to another forge (GitHub-era leftovers)."""
    from app import release_acceptance
    if release_acceptance.forge_provider() != "gitea" or not isinstance(data, dict):
        return data
    root = forge_web_root()
    prs = [row for row in data.get("prs", [])
           if isinstance(row, dict) and str(row.get("url", "")).startswith(root)]
    return {**data, "prs": prs}


def forge_pull_url(repo, number):
    from app import release_acceptance
    base = release_acceptance.forge_base().rstrip("/")
    if base == "https://api.github.com":
        root = "https://github.com"
    elif base.endswith("/api/v1"):
        root = base[:-len("/api/v1")]
    else:
        root = base
    slug = "/pulls/" if release_acceptance.forge_provider() == "gitea" else "/pull/"
    return root.rstrip("/") + "/" + repo + slug + str(number)


def instant(value):
    try:
        d = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return d if d.tzinfo else None
    except (ValueError, AttributeError, TypeError):
        return None


def valid_sha(value):
    return isinstance(value, str) and SHA.fullmatch(value) is not None


def branch_contains_head(github, prefix, branch_sha, head, cache):
    """True when the current branch already contains this PR head.

    The pipeline advances Preview/Main by a tested direct push and leaves the
    delivery PR open for provenance. Once that happens the old exact-candidate
    receipt is tied to a previous base, so it must not be shown as a missing
    test receipt: the PR is already delivered. Compare is read-only and its
    result is cached for one scan.
    """
    if not valid_sha(branch_sha) or not valid_sha(head):
        return None
    if branch_sha == head:
        return True
    key = (branch_sha, head)
    if key in cache:
        return cache[key]
    from app import release_acceptance
    relation = None
    if release_acceptance.forge_provider() == "gitea":
        try:
            # Prefer the local object database. Unknown (for example a missing
            # PR object) is never stored as a negative result.
            relation = release_acceptance.contains(head, branch_sha)
        except release_acceptance.AcceptanceError:
            relation = None
        if relation is not None:
            cache[key] = relation
            return relation
    try:
        row = github("GET", prefix + "/compare/" + branch_sha + "..." + head)
        total = row.get("total_commits") if isinstance(row, dict) else None
        status = row.get("status") if isinstance(row, dict) else None
        if type(total) is int and total == 0 or status in {"behind", "identical"}:
            relation = True
        elif status in {"ahead", "diverged"}:
            relation = False
    except (OSError, ValueError, KeyError, TypeError):
        relation = None
    if relation is not None:
        cache[key] = relation
        if release_acceptance.forge_provider() == "gitea":
            release_acceptance._ancestry_cache_write(
                release_acceptance._ancestry_key(head, branch_sha), relation)
    return relation


def _actions_rows(statuses):
    from app import release_acceptance
    rows = []
    for item in statuses if isinstance(statuses, list) else []:
        if not isinstance(item, dict) or item.get("context") != release_acceptance.ACTIONS_CONTEXT:
            continue
        state = item.get("state") or item.get("status")
        stamp = instant(item.get("created_at"))
        if state not in {"pending", "success", "failure", "error"} or stamp is None:
            continue
        rows.append((stamp, item, release_acceptance.actions_binding(item), state))

    def rank(row):
        ident = row[1].get("id")
        return (ident if type(ident) is int else -1, row[0])

    rows.sort(key=rank, reverse=True)
    return rows


def _actions_candidate(statuses, head):
    """Newest exact-candidate merge for this head. Never a MacCI description."""
    if not valid_sha(head):
        return None
    for _stamp, _item, binding, _state in _actions_rows(statuses):
        if binding is None:
            continue
        desc_head, _base, desc_merge, _tree = binding
        if desc_head == head and valid_sha(desc_merge):
            return desc_merge
    return None


_ACTIONS_RUN = re.compile(r"\Arun=([0-9]{1,20}) job=exact-candidate ")


def actions_run_number(description):
    """Run id written by delivery-ci, or None when the description has none."""
    if not isinstance(description, str):
        return None
    match = _ACTIONS_RUN.match(description)
    if match is None:
        return None
    number = int(match.group(1))
    if number <= 0 or number > 1_000_000_000:
        return None
    return number


def _stamp_actions_run(test, description):
    if not isinstance(test, dict):
        return test
    number = actions_run_number(description)
    if number is None:
        test["actions_run_checked"] = True
    else:
        test["actions_run"] = number
    return test


def _actions_run_recorded(test):
    if not isinstance(test, dict):
        return False
    number = test.get("actions_run")
    if type(number) is int and not isinstance(number, bool):
        return True
    return test.get("actions_run_checked") is True


def _actions_evidence(statuses, base):
    """Current Gitea Actions receipt. None when this forge has no such status."""
    rows = _actions_rows(statuses)
    if not rows:
        return None
    _stamp, item, binding, state = rows[0]
    if binding is None or binding[1] != base:
        return {"state": "unknown"}
    shown = "failure" if state == "error" else state
    result = {"state": shown, "started_at": None, "finished_at": item.get("created_at"),
              "duration_seconds": None,
              "tested_merge": binding[2] if valid_sha(binding[2]) else None}
    _stamp_actions_run(result, item.get("description"))
    if state == "success":
        result["phase"] = "passed"
    elif state == "pending":
        result["phase"] = "pending"
    return result


def _actions_diagnostic(statuses, base, candidate, owner):
    from app import release_acceptance
    result = {"source": "gitea_exact_candidate", "at": None,
              "reason": "test_receipt_missing", "matches": False}
    if not isinstance(statuses, list) or any(not isinstance(row, dict) for row in statuses):
        return {**result, "reason": "test_status_response_invalid"}
    rows = _actions_rows(statuses)
    if not rows:
        return result
    stamp, latest, binding, state = rows[0]
    result["at"] = stamp.isoformat()
    creator = latest.get("creator")
    login = None
    if isinstance(creator, dict):
        login = creator.get("login") or creator.get("username") or creator.get("user_name")
    if isinstance(login, str) and login and login != owner:
        return {**result, "reason": "test_receipt_creator_untrusted"}
    if state != "success":
        return {**result, "reason": "test_receipt_not_success"}
    if not valid_sha(base) or not valid_sha(candidate):
        return {**result, "reason": "test_candidate_invalid"}
    if binding is None or binding[1] != base or binding[2] != candidate:
        return {**result, "reason": "test_receipt_candidate_mismatch"}
    return {**result, "reason": None, "matches": True}


def evidence(statuses, base):
    from app import release_acceptance
    if release_acceptance.forge_provider() == "gitea":
        # Missing Actions evidence stays unknown. Do not parse a MacCI context.
        return _actions_evidence(statuses, base) or {"state": "unknown"}
    matching = []
    for item in statuses:
        if item.get("context") != CONTEXT:
            continue
        match = STATUS.fullmatch(item.get("description") or "")
        if not match or match[1] != base or match[3] not in PHASES:
            continue
        if item.get("state") not in {"pending", "success", "failure", "error"}:
            continue
        if instant(item.get("created_at")) is None:
            continue
        matching.append((item, match))
    if not matching:
        return {"state": "unknown"}
    matching.sort(key=lambda pair: instant(pair[0]["created_at"]), reverse=True)
    item, match = matching[0]
    state = item["state"]
    # Only a pending event directly preceding this terminal attempt is a start.
    start = item["created_at"] if state == "pending" else (
        matching[1][0]["created_at"] if len(matching) > 1 and matching[1][0]["state"] == "pending" else None)
    end = None if state == "pending" else item["created_at"]
    elapsed = (instant(end) - instant(start)).total_seconds() if end and start else None
    return {"state": state, "started_at": start, "finished_at": end,
            "duration_seconds": int(elapsed) if elapsed is not None and elapsed >= 0 else None,
            "phase": match[3], "tested_merge": match[2] if valid_sha(match[2]) else None}


def advisory_progress(statuses, base, candidate, test, owner, now=None):
    """Advisory heartbeat must belong to the current pending attempt."""
    if test.get("state") != "pending" or not valid_sha(candidate):
        return None
    started = instant(test.get("started_at"))
    if not started:
        return None
    now = now or datetime.now(timezone.utc)
    rows = []
    for item in statuses:
        if (item.get("context") != "macmini/progress-v1" or item.get("state")!="pending"
                or (item.get("creator") or {}).get("login")!=owner):
            continue
        match=STATUS.fullmatch(item.get("description") or "")
        at=instant(item.get("created_at"))
        if (match and match[1]==base and match[2]==candidate and
            match[3] in {"setup","fetch","context","dependencies","test","cleanup"}
            and at and started<=at<=now):
            rows.append((at,match[3]))
    if not rows:
        return None
    at,phase=max(rows,key=lambda x:x[0])
    return {"phase":phase,"heartbeat_at":at.isoformat(),
            "heartbeat_stale":(now-at).total_seconds()>120,
            "elapsed_seconds":max(0,int((now-started).total_seconds()))}


def receipt_diagnostic(statuses, base, candidate, owner):
    """Read-only assessment of the newest raw status, not merge authority.

    GitHub returns raw statuses newest first. Never fall back to an older
    success or expose arbitrary status descriptions or actor names.
    Gitea Actions receipts use the exact-candidate context and may omit creator.
    """
    from app import release_acceptance
    if release_acceptance.forge_provider() == "gitea":
        return _actions_diagnostic(statuses, base, candidate, owner)
    result = {"source": "github_raw_statuses", "at": None,
              "reason": "test_receipt_missing", "matches": False}
    if not isinstance(statuses, list) or any(not isinstance(row, dict) for row in statuses):
        return {**result, "reason": "test_status_response_invalid"}
    latest = next((row for row in statuses if row.get("context") == CONTEXT), None)
    if latest is None:
        return result
    stamp = instant(latest.get("created_at"))
    if stamp:
        result["at"] = stamp.isoformat()
    creator = latest.get("creator")
    if not isinstance(creator, dict) or not isinstance(creator.get("login"), str) or not creator["login"]:
        return {**result, "reason": "test_receipt_creator_missing"}
    if creator["login"] != owner:
        return {**result, "reason": "test_receipt_creator_untrusted"}
    if latest.get("state") != "success":
        return {**result, "reason": "test_receipt_not_success"}
    if not valid_sha(base) or not valid_sha(candidate):
        return {**result, "reason": "test_candidate_invalid"}
    if latest.get("description") != f"base={base} merge={candidate} passed":
        return {**result, "reason": "test_receipt_candidate_mismatch"}
    if stamp is None:
        return {**result, "reason": "test_status_response_invalid"}
    return {**result, "reason": None, "matches": True}


def _actions_historical(statuses, base, candidate, owner):
    """Older Actions successes only. A MacCI description is not a past pass."""
    if not valid_sha(base):
        return None
    previous = []
    for stamp, item, binding, state in _actions_rows(statuses):
        if state != "success" or binding is None:
            continue
        creator = item.get("creator")
        login = None
        if isinstance(creator, dict):
            login = creator.get("login") or creator.get("username") or creator.get("user_name")
        if isinstance(login, str) and login and login != owner:
            continue
        _head, old_base, old_merge, _tree = binding
        if not valid_sha(old_base) or not valid_sha(old_merge):
            continue
        if old_base == base and (not valid_sha(candidate) or old_merge == candidate):
            continue
        previous.append((stamp, {"base": old_base, "merge": old_merge,
                                  "finished_at": item.get("created_at"),
                                  "reason": "base_changed" if old_base != base else "candidate_changed"}))
    return max(previous, key=lambda pair: pair[0])[1] if previous else None


def historical_pass(statuses, base, candidate, owner):
    """Return trusted past success for this HEAD, never current merge authority."""
    from app import release_acceptance
    if release_acceptance.forge_provider() == "gitea":
        return _actions_historical(statuses, base, candidate, owner)
    if not valid_sha(base):
        return None
    previous = []
    for row in statuses:
        if not isinstance(row, dict):
            continue
        creator, description = row.get("creator"), row.get("description")
        if (row.get("context") != CONTEXT or row.get("state") != "success"
                or not isinstance(creator, dict) or creator.get("login") != owner
                or not isinstance(description, str)):
            continue
        match = STATUS.fullmatch(description)
        stamp = instant(row.get("created_at"))
        if not match or match[3] != "passed" or not valid_sha(match[2]) or stamp is None:
            continue
        old_base, old_merge = match[1], match[2]
        if old_base == base and (not valid_sha(candidate) or old_merge == candidate):
            continue
        previous.append((stamp, {"base": old_base, "merge": old_merge,
                                  "finished_at": row["created_at"],
                                  "reason": "base_changed" if old_base != base else "candidate_changed"}))
    return max(previous, key=lambda pair: pair[0])[1] if previous else None


def head_status_diagnostic(statuses):
    """Describe the latest test signal separately from exact-base evidence.

    Gitea uses the newest Actions row. GitHub keeps the MacCI context.
    A failure is worth displaying even when its binding is stale. It must
    NOT authorize a merge or be treated as an exact verified test result.
    """
    from app import release_acceptance
    if release_acceptance.forge_provider() == "gitea":
        rows = _actions_rows(statuses)
        if not rows:
            return {"state": "unknown", "at": None}
        _stamp, item, _binding, state = rows[0]
        shown = "failure" if state == "error" else state
        return {"state": shown, "at": item.get("created_at")}
    rows = [(instant(item.get("created_at")), item) for item in statuses
            if isinstance(item, dict) and item.get("context") == CONTEXT
            and item.get("state") in {"pending", "success", "failure", "error"}
            and instant(item.get("created_at")) is not None]
    if not rows:
        return {"state": "unknown", "at": None}
    _, latest = max(rows, key=lambda pair: pair[0])
    return {"state": latest["state"], "at": latest["created_at"]}


def attempt_log(number, head, base, test, repo=None):
    # Exact repository and filenames only. Read a bounded tail without following
    # symlinks, return enumerated stages/counts, never arbitrary log text.
    if type(number) is not int or number <= 0 or not valid_sha(head) or not valid_sha(base):
        return None
    if test.get("state") not in {"success", "failure", "error"} or not test.get("started_at") or not test.get("finished_at"):
        return None
    repo = repo or REPO
    if not valid_repository(repo):
        return None
    path = LOG_ROOT / f"{repo.replace('/', '--')}-{number}-{head[:12]}-{base[:12]}.log"
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            updated = datetime.fromtimestamp(info.st_mtime, timezone.utc)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or updated < instant(test["started_at"])
                or updated.timestamp() > instant(test["finished_at"]).timestamp() + 5):
                return None
            stream.seek(max(0, info.st_size - 128_000))
            text = stream.read(128_000).decode("utf-8", errors="replace")
    except (OSError, ValueError, TypeError):
        return None
    # Old attempts are appended; inspect only the last recognizable test launch.
    if "+ git init --bare " not in text:
        return None
    return text.rsplit("+ git init --bare ", 1)[1]


def log_summary(number, head, base, test, repo=None):
    text = attempt_log(number, head, base, test, repo)
    if text is None:
        return None
    summaries = []
    for line in text.splitlines():
        # Real pytest -q terminal summary: all tokens must match the grammar.
        clean = line.strip().strip("=").strip()
        if not re.fullmatch(r"\d+ (?:passed|failed|skipped|errors?|xfailed|xpassed|deselected|warnings?)(?:, \d+ (?:passed|failed|skipped|errors?|xfailed|xpassed|deselected|warnings?))* in \d+(?:\.\d+)?s(?: \([0-9:]+\))?", clean):
            continue
        summaries.append({key: int(n) for n, key in COUNT.findall(clean)})
    counts = summaries[-1] if summaries else None
    if counts and test["state"] == "success" and (counts.get("failed", 0) or counts.get("error", 0) or counts.get("errors", 0)):
        counts = None
    if counts and test.get("phase") not in {"passed", "pytest-failed", "compile-failed", "frontend-failed", "test-failed"}:
        counts = None
    return {"pytest": counts, "phase": test.get("phase"), "source": "MacCI local log summary"}



# Diagnostic output is extracted rather than returning candidate-controlled raw
# text. In particular assertion values, environment, URLs and tokens are omitted.
def failure_log(number, head, base, test, repo):
    if test.get("state") not in {"failure", "error"}:
        return None
    text = attempt_log(number, head, base, test, repo)
    if text is None:
        return None
    patterns = (
        r"^\s*(?:FAILED|ERROR)\s+((?:tests/)[A-Za-z0-9_/]{1,120}\.py::[A-Za-z_][A-Za-z0-9_:]{1,160})",
        r"^\s*((?:tests/|app/|scripts/|deploy/)[A-Za-z0-9_/.-]{1,180}\.py:\d{1,7}):\s*([A-Za-z_][A-Za-z0-9_]{0,60}(?:Error|Exception))\b",
        r"^\s*E\s+([A-Za-z_][A-Za-z0-9_]{0,60}(?:Error|Exception))\b",
        r"^\s*E\s+assert\s+(-?\d{1,9}|True|False|None)\s*(==|!=|<=|>=|<|>)\s*(-?\d{1,9}|True|False|None)\s*$",
        r"^\s*((?:frontend/)?(?:src|tests)/[A-Za-z0-9_./-]{1,180}\.tsx?\(\d{1,7},\d{1,7}\):\s*TS\d{4,5})\b",
        r"^\s*(?:npm ERR!|npm error)\s+(code [A-Z0-9_]{1,40})\s*$",
        r"^\s*(?:=+\s*)?(\d+ (?:passed|failed|errors?)(?:, \d+ (?:passed|failed|skipped|errors?|warnings?))* in \d+(?:\.\d+)?s)(?:\s*=+)?\s*$",
    )
    lines = []
    for line in text.splitlines():
        for pattern in patterns:
            match = re.search(pattern, line)
            if match:
                value = " ".join(match.groups())
                if value not in lines:
                    lines.append(value)
                break
    return {"lines": lines[-100:], "source": "MacCI local log", "filtered": True}


def current_failure(number, head, base):
    """Select only a current cached failure in the foundation Preview."""
    if target() != (REPO, "preview") or type(number) is not int or number <= 0 or not valid_sha(head) or not valid_sha(base):
        raise ValueError("当前环境或候选不支持回执操作")
    data = snapshot(merge_active_snapshot(read_snapshot()))
    if data.get("stale"):
        raise ValueError("任务快照已过期，请先同步")
    for row in data.get("prs", []):
        if (row.get("number"), row.get("head"), row.get("base")) == (number, head, base):
            test = row.get("test") or {}
            if row.get("merge_state") in {"open", "draft"} and test.get("state") in {"failure", "error"} and valid_sha(test.get("tested_merge")):
                return row
    raise ValueError("当前候选已变化或没有失败测试，请刷新任务")


def queued_report(number, head, base, test):
    """Inspect the existing trusted sender outbox; never create a receipt."""
    folder = LOG_ROOT / "report-outbox"
    try:
        info = folder.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            return "unavailable"
        end, start = instant(test.get("finished_at")), instant(test.get("started_at"))
        if not end:
            return "unavailable"
        for path in sorted(folder.glob("*.json"))[:2000]:
            if not re.fullmatch(r"[0-9a-f]{32}\.json", path.name):
                continue
            try:
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                with os.fdopen(fd, "rb") as stream:
                    info = os.fstat(stream.fileno())
                    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077 or info.st_size > 16384:
                        continue
                    report = json.loads(stream.read(16385))
                if (report.get("schema"), report.get("repository"), report.get("pr"), report.get("head"),
                    report.get("base"), report.get("merge"), report.get("state"), report.get("phase"), report.get("run_id")) != (
                    1, REPO, number, head, base, test.get("tested_merge"), test.get("state"), test.get("phase"), path.stem):
                    continue
                began, finished = report.get("started_at"), report.get("finished_at")
                if type(began) is int and type(finished) is int and began <= finished and abs(finished-end.timestamp()) <= 120 and (not start or began >= start.timestamp()-5):
                    return "queued"
            except (OSError, ValueError, TypeError, AttributeError):
                continue
        return "missing"
    except FileNotFoundError:
        return "missing"
    except OSError:
        return "unavailable"


def failure_delivery_detail(number, head, base):
    row = current_failure(number, head, base)
    test = row["test"]
    delivered = bool(test.get("failure_report"))
    queue = "delivered" if delivered else queued_report(number, head, base, test)
    return {"delivery": queue, "report": test.get("failure_report"),
            "log": failure_log(number, head, base, test, REPO)}


def retry_failure_delivery(number, head, base):
    # POST remains an exact live validation path; the diagnostic GET below is
    # served from the persisted projection only.
    current_failure_verified(number, head, base)
    detail = failure_delivery_detail(number, head, base)
    if detail["delivery"] == "delivered":
        return {"state": "delivered"}
    if detail["delivery"] != "queued":
        raise ValueError("未找到本次测试待发送回执，请同步任务并检查历史队列")
    # Gitea Actions writes delivery-ci/exact-candidate. Do not kick the
    # deployment sender to replay a MacCI test comment.
    raise ValueError("测试状态由 Gitea Actions 的 delivery-ci/exact-candidate 写入，不再由部署回执服务重发。部署失败会自动重试。")


def current_failure_verified(number, head, base):
    if target() != (REPO, "preview") or type(number) is not int or number <= 0 or not valid_sha(head) or not valid_sha(base):
        raise ValueError("当前环境或候选不支持回执操作")
    data = project_snapshot(merge_active_snapshot(read_snapshot()))
    if data.get("stale"):
        raise ValueError("任务快照已过期，请先同步")
    for row in data.get("prs", []):
        if (row.get("number") == number and row.get("head") == head
                and row.get("test", {}).get("tested_base") == base
                and row.get("test", {}).get("state") in {"failure", "error"}):
            return row
    raise ValueError("未找到当前精确候选的测试失败回执")


def explicit_issue_refs(body):
    """Recognize explicit Issue references only; not generic unlabelled #numbers."""
    if not isinstance(body, str):
        return []
    # GitHub standard closing keywords or deliberate issue/task labels.
    found = set()
    for match in re.finditer(
            r"(?im)\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?|refs?|relates?\s+to|"
            r"related(?:\s+to)?|issue|task|关联(?:任务|需求|issue))\s*:?\s*"
            r"(?:https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/issues/)?#?([1-9][0-9]{0,6})\b",
            body[:40000]):
        found.add(int(match.group(1)))
    return sorted(found)


def list_all_prs(github, prefix):
    """Traverse stable creation order, deduplicate, and fail closed on bad pages."""
    rows = {}
    page = 1
    while True:
        batch = github("GET", prefix + "/pulls?state=all&sort=created&direction=asc&per_page=100&page=" + str(page))
        if not isinstance(batch, list) or len(batch) > 100:
            raise ValueError("Invalid PR page")
        previous = len(rows)
        for row in batch:
            if not isinstance(row, dict) or type(row.get("number")) is not int or row["number"] <= 0:
                raise ValueError("Invalid PR entry")
            rows[row["number"]] = row
        if len(batch) < 100:
            return sorted(rows.values(), key=lambda row: row["number"], reverse=True)
        if len(rows) == previous:
            raise ValueError("PR pagination did not advance")
        page += 1


def failure_report(comments, repo, number, head, base, test):
    """Diagnostic only. Exact candidate and latest terminal attempt required."""
    if test.get("state") not in {"failure", "error"} or not valid_sha(test.get("tested_merge")):
        return None
    end = instant(test.get("finished_at"))
    start = instant(test.get("started_at"))
    if not end:
        return None
    reports = []
    for comment in comments:
        body = comment.get("body") or ""
        if (comment.get("author_association") != "OWNER" or
                (comment.get("user") or {}).get("login") != repo.split("/")[0] or
                comment.get("updated_at") != comment.get("created_at") or
                not isinstance(body,str) or not body.startswith("[MACCI_REPORT] ") or len(body)>12000):
            continue
        try:
            row = json.loads(body[len("[MACCI_REPORT] "):])
            if not isinstance(row,dict) or row.get("schema")!=1:
                continue
            if (row.get("repository"),row.get("pr"),row.get("head"),row.get("base"),row.get("merge"),
                row.get("state"),row.get("phase")) != (repo,number,head,base,test["tested_merge"],test["state"],test.get("phase")):
                continue
            run = row.get("run_id")
            if not isinstance(run,str) or not re.fullmatch(r"[0-9a-f]{32}",run):
                continue
            finished = row.get("finished_at")
            began = row.get("started_at")
            if type(finished) is not int or type(began) is not int or began>finished or abs(finished-end.timestamp())>120 or (start and began<start.timestamp()-5):
                continue
            entries=[]
            if not isinstance(row.get("failures"),list):
                continue
            for item in row["failures"][:12]:
                if not isinstance(item,dict):
                    continue
                file,category=item.get("file"),item.get("category")
                if not isinstance(file,str) or not isinstance(category,str) or ".." in Path(file).parts:
                    continue
                if category=="pytest_failure" and re.fullmatch(r"tests/[A-Za-z0-9_/]{1,120}\.py",file):
                    name=item.get("test")
                    if isinstance(name,str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,79}(?:::[A-Za-z_][A-Za-z0-9_]{0,79})?",name):
                        entries.append({"file":file,"test":name,"category":category})
                elif ((re.fullmatch(r"TS\d{4}",category) and re.fullmatch(r"frontend/src/[A-Za-z0-9_/-]{1,120}\.tsx?",file))
                      or (category == "node_test_failure" and re.fullmatch(r"frontend/(?:src|tests)/[A-Za-z0-9_./-]{1,160}\.test\.mjs",file))):
                    line,col=item.get("line"),item.get("column")
                    if type(line) is int and type(col) is int and 0<line<=999999 and 0<col<=999999:
                        entries.append({"file":file,"category":category,"line":line,"column":col})
            reports.append((finished,{"run_id":run,"failures":entries,"phase":row["phase"]}))
        except (ValueError,TypeError,KeyError,OverflowError):
            continue
    return max(reports,key=lambda pair:pair[0])[1] if reports else None


def list_updated_prs(github, prefix, since):
    """GitHub pulls has no since parameter; stop at the overlapping watermark."""
    rows = {}
    page = 1
    while True:
        batch = github("GET", prefix + "/pulls?state=all&sort=updated&direction=desc&per_page=100&page=" + str(page))
        if not isinstance(batch, list) or len(batch) > 100:
            raise ValueError("Invalid updated PR page")
        before = len(rows)
        older = False
        for row in batch:
            if not isinstance(row, dict) or type(row.get("number")) is not int or row["number"] <= 0:
                raise ValueError("Invalid PR entry")
            updated = instant(row.get("updated_at"))
            if updated is None:
                raise ValueError("Missing PR update time")
            if updated < since:
                older = True
            else:
                rows[row["number"]] = row
        if older or len(batch) < 100:
            return list(rows.values())
        if len(rows) == before:
            raise ValueError("Updated PR pagination did not advance")
        page += 1


def collect(github, repo=None, branch=None, *, cached=None, listings=None, ref_shas=None):
    current = target() if repo is None else (repo, branch or "main")
    if current is None or not valid_repository(current[0]):
        raise ValueError("No verified application repository")
    repo, branch = current
    prefix = "/repos/" + repo
    prs = list_all_prs(github, prefix) if listings is None else listings
    # The PR's base.sha can be stale after preview/main advances. A pending
    # test is valid only against the actual current target branch SHA.
    branch_row = github("GET", prefix + "/branches/" + branch)["commit"]
    latest_sha = branch_row.get("sha") or branch_row.get("id")
    if not valid_sha(latest_sha):
        raise ValueError("Invalid current branch")
    def branch_tip(name):
        from app import release_acceptance
        try:
            row = github("GET", prefix + "/branches/" + name)["commit"]
        except (OSError, ValueError, KeyError, TypeError, release_acceptance.AcceptanceError):
            return None
        value = row.get("sha") or row.get("id")
        return value if valid_sha(value) else None

    if branch == "preview":
        preview_sha, main_sha = latest_sha, branch_tip("main")
    else:
        main_sha, preview_sha = latest_sha, branch_tip("preview")
    if isinstance(ref_shas, dict):
        if valid_sha(main_sha):
            ref_shas["main"] = main_sha
        if valid_sha(preview_sha):
            ref_shas["preview"] = preview_sha
    rows = []
    contained = {}
    cached = cached or {}
    for listing in prs:
        observed_at = datetime.now(timezone.utc).isoformat()
        number = listing["number"]
        # GitHub's list endpoint may omit mergeable/mergeable_state. Refresh
        # open PR details or the UI can silently hide a dirty Draft PR.
        pr = github("GET", prefix + "/pulls/" + str(number)) if listing.get("state") == "open" else listing
        head, base = pr["head"]["sha"], pr["base"]["sha"]
        if type(number) is not int or number <= 0 or not valid_sha(head) or not valid_sha(base):
            continue
        # Same-repository preview and main requests both belong to this app.
        # A preview-base delivery was invisible while the app tracked main.
        base_ref = pr["base"].get("ref")
        if base_ref not in {"main", "preview"} or (pr["head"].get("repo") or {}).get("full_name") != repo:
            continue
        tip = preview_sha if base_ref == "preview" else main_sha
        # Forge conflict gate: GitHub exposes mergeable_state=dirty, Gitea only
        # mergeable=false; both mean the open PR cannot be merged as-is.
        # /pulls/N/files lists PR-changed files, not necessarily the exact
        # conflicting hunks; label them as candidates, never as proven conflicts.
        from app import release_acceptance
        if release_acceptance.forge_provider() == "gitea":
            blocked = pr.get("state") == "open" and pr.get("mergeable") is False
        else:
            blocked = (pr.get("state") == "open" and pr.get("mergeable") is False
                       and pr.get("mergeable_state") == "dirty")
        candidates = []
        file_total = pr.get("changed_files")
        if blocked:
            files = github("GET", prefix + "/pulls/" + str(number) + "/files?per_page=100")
            if isinstance(files, list):
                candidates = [f["filename"] for f in files
                              if isinstance(f, dict) and isinstance(f.get("filename"), str)
                              and len(f["filename"]) <= 180 and not f["filename"].startswith("/")
                              and ".." not in Path(f["filename"]).parts][:100]
        if pr.get("state") == "open" and valid_sha(tip):
            base = tip
        merged = bool(pr.get("merged_at"))
        merge = pr.get("merge_commit_sha") if merged else None
        old = cached.get(number, {})
        # The merge object is immutable. Reuse only exact verified parents;
        # status receipts remain live and must be fetched for open PRs.
        if merged and valid_sha(merge) and old.get("merge_sha") == merge and old.get("head") == head and valid_sha(old.get("base")):
            base = old["base"]
        elif merged and valid_sha(merge):
            commit = github("GET", prefix + "/git/commits/" + merge)
            parents = [p["sha"] for p in commit["parents"]]
            # Closed PR base ref may advance. Use the actual merged parents.
            base = parents[0] if len(parents) == 2 and parents[1] == head and valid_sha(parents[0]) else None
        eligible = not merged and pr.get("state") == "open" and not pr.get("draft")
        delivery_relation = (branch_contains_head(github, prefix, preview_sha, head, contained)
                             if eligible else False)
        delivered = delivery_relation is True
        publication_relation = (branch_contains_head(github, prefix, main_sha, head, contained)
                                if eligible and valid_sha(main_sha) else None)
        published = publication_relation is True
        from app import release_acceptance
        gitea = release_acceptance.forge_provider() == "gitea"
        cached_test = old.get("test") if isinstance(old.get("test"), dict) else {}
        if (merged and old.get("merge_sha") == merge and old.get("head") == head
                and old.get("github_updated_at") == pr.get("updated_at")
                and pr.get("updated_at") and old.get("base") == base
                and cached_test.get("state") == "success"
                and (not gitea or (cached_test.get("delivery_evidence") is True
                                   and _actions_run_recorded(cached_test)))):
            # Historical success is display evidence, never merge authority.
            # Gitea reuses it only after this head's exact-candidate stamp is stored.
            rows.append({**old, "observed_at": observed_at, "title": str(pr.get("title", ""))[:300],
                         "delivered_preview": delivered, "published_in_main": published,
                         "delivery_relation_state": "contains" if delivered else "unknown" if delivery_relation is None else "not_contains",
                         "published_in_main_state": "published" if published else "unknown" if publication_relation is None else "not_published",
                         "linked_issues": explicit_issue_refs(pr.get("body"))})
            continue
        statuses = github("GET", prefix + "/commits/" + head + "/statuses?per_page=100")
        if not isinstance(statuses, list):
            raise ValueError("Invalid statuses")
        owner = repo.split("/")[0]
        if gitea:
            # Deterministic merge is the Actions quadruple. merge_commit_sha
            # stays empty, and a MacCI description is not a candidate.
            candidate = _actions_candidate(statuses, head)
            test_statuses = statuses
        else:
            # A base-only match may display a terminal result from a different
            # merge candidate. Pending entries initially use merge=unknown;
            # preserve them, but require exact merge identity for every terminal
            # result. This scan is GitHub history only.
            candidate = merge if merged else pr.get("merge_commit_sha")
            if not valid_sha(candidate):
                for item in sorted(statuses, key=lambda row: row.get("created_at") or "", reverse=True):
                    match = STATUS.fullmatch(item.get("description") or "")
                    if (item.get("context") == CONTEXT and match and valid_sha(match[2])
                            and (item.get("creator") or {}).get("login") == owner):
                        candidate = match[2]
                        break
            exact_statuses = []
            for item in statuses:
                match = STATUS.fullmatch(item.get("description") or "")
                if item.get("context") != CONTEXT or not match:
                    continue
                if (item.get("creator") or {}).get("login") != owner:
                    continue
                if item.get("state") == "pending":
                    if match[2] == "unknown" or not valid_sha(candidate) or match[2] == candidate:
                        exact_statuses.append(item)
                elif not valid_sha(candidate) or match[2] == candidate:
                    exact_statuses.append(item)
            if not exact_statuses and not valid_sha(candidate):
                # Statuses without a creator predate the ownership binding. Keep the
                # historical signal compatible; receipt_diagnostic flags the anomaly.
                exact_statuses = [item for item in statuses
                                  if item.get("context") == CONTEXT
                                  and STATUS.fullmatch(item.get("description") or "")]
            test_statuses = exact_statuses
        test = evidence(test_statuses, base) if valid_sha(base) else {"state": "unknown"}
        if gitea and delivered and test.get("state") == "unknown":
            # Preview advanced after this open head was accepted. Keep that
            # Actions success only when it is bound to this head.
            success_rows = [row for row in _actions_rows(test_statuses)
                            if row[3] == "success" and row[2] is not None and row[2][0] == head]
            if success_rows:
                _stamp, item, binding, _state = success_rows[0]
                test = {"state": "success", "started_at": None,
                        "finished_at": item.get("created_at"), "duration_seconds": None,
                        "phase": "passed",
                        "tested_merge": binding[2] if valid_sha(binding[2]) else None,
                        "delivery_evidence": True}
                _stamp_actions_run(test, item.get("description"))
        elif gitea and merged and test.get("state") == "success" and test.get("delivery_evidence") is not True:
            # The receipt base still matches. Record that this head owns the
            # newest success so a later rebuild can rebind. An older success,
            # or a success for another head, is not this delivery.
            action_rows = _actions_rows(test_statuses)
            if (action_rows and action_rows[0][3] == "success" and action_rows[0][2] is not None
                    and action_rows[0][2][0] == head and valid_sha(action_rows[0][2][2])):
                test["delivery_evidence"] = True
        if pr.get("state") == "open":
            if gitea:
                test["receipt_diagnostic"] = receipt_diagnostic(statuses, base, candidate, owner)
                test["previous_pass"] = historical_pass(statuses, base, candidate, owner)
            else:
                test["progress"] = advisory_progress(statuses, base, pr.get("merge_commit_sha"), test, owner)
                test["receipt_diagnostic"] = receipt_diagnostic(statuses, base, pr.get("merge_commit_sha"), owner)
                test["previous_pass"] = historical_pass(statuses, base, pr.get("merge_commit_sha"), owner)
        log = log_summary(number, head, base, test, repo)
        if not gitea and test.get("state") in {"failure", "error"} and test.get("tested_merge"):
            comments = github("GET", prefix + "/issues/" + str(number) + "/comments?per_page=100")
            if isinstance(comments,list):
                test["failure_report"] = failure_report(comments,repo,number,head,base,test)
        rows.append({"number": number, "observed_at": observed_at, "title": str(pr.get("title", ""))[:300],
                     "created_at": pr.get("created_at"), "github_updated_at": pr.get("updated_at"),
                     "url": forge_pull_url(repo, number),
                     "owner": str((pr.get("user") or {}).get("login") or "未指定")[:100],
                     "linked_issues": explicit_issue_refs(pr.get("body")),
                     "head": head, "base": base, "head_branch": pr["head"].get("ref"),
                     "base_branch": pr["base"].get("ref"), "delivered_preview": delivered,
                     "published_in_main": published,
                     "delivery_relation_state": "contains" if delivered else "unknown" if delivery_relation is None else "not_contains",
                     "published_in_main_state": "published" if published else "unknown" if publication_relation is None else "not_published",
                     "test": test, "log": log,
                     "head_status": head_status_diagnostic(statuses),
                     "merge_state": "merged" if merged else "closed" if pr.get("state") == "closed" else "draft" if pr.get("draft") else "open",
                     "merge_blocked": blocked,
                     "conflict": {"blocked": blocked, "base_sha": tip if valid_sha(tip) else latest_sha,
                                  "candidate_files": candidates,
                                  "file_scope": "PR 修改文件（非已确认的逐文件冲突）",
                                  "reason": (("目标分支存在合并冲突" if gitea else "GitHub 确认 PR 与目标分支存在合并冲突") if blocked else None)},
                     "mergeability": pr.get("mergeable_state") if isinstance(pr.get("mergeable_state"), str) else "unknown",
                     "merged_at": pr.get("merged_at"), "merge_sha": merge if valid_sha(merge) else None})
    return rows


def sync(github, *, force=False):
    current_target = target()
    if current_target is None:
        return
    current = read_snapshot()
    previous = instant(current.get("synced_at"))
    if not force and previous and (datetime.now(timezone.utc) - previous).total_seconds() < 300:
        return
    data = {"synced_at": datetime.now(timezone.utc).isoformat(),
            "repository": current_target[0], "branch": current_target[1],
            "prs": collect(github, *current_target)}
    CACHE.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=CACHE.parent, delete=False) as out:
        try:
            json.dump(data, out, ensure_ascii=False)
            out.close()
            os.replace(out.name, CACHE)
        finally:
            if os.path.exists(out.name):
                os.unlink(out.name)


def read_snapshot(data=None):
    """Load and validate a tracking snapshot without deriving live evidence."""
    current = target()
    try:
        if data is None:
            data = json.loads(CACHE.read_text(encoding="utf-8"))
        dt = instant(data["synced_at"])
        if (current is None or data.get("repository") != current[0]
                or data.get("branch") != current[1]
                or dt is None or not isinstance(data["prs"], list)):
            raise ValueError("invalid snapshot")
    except (OSError, ValueError, KeyError, TypeError):
        return {"synced_at": None, "stale": True, "prs": []}
    now = datetime.now(timezone.utc)
    active_dt = instant(data.get("active_synced_at"))
    stale = ((now - dt).total_seconds() > 600 or data.get("projection_stale") is True)
    if active_dt:
        stale = stale or (now - active_dt).total_seconds() > 120
    return {**data, "stale": stale}


def _publication_error(error):
    # Only retain the existing machine code, never transport text or a URL.
    match = re.match(r"(GH-[A-Z0-9-]{1,40})(?:：|:|$)", str(error))
    return match.group(1) if match else type(error).__name__


def _deployment_rows(path):
    """Deployment evidence. Heartbeats must not evict an install or update."""
    reader = getattr(operations, "deployment_events", None)
    if callable(reader):
        return reader(path)
    return _legacy_deployment_events(path)


def _legacy_deployment_events(path):
    """Read deployment codes when the installed operations module lacks that filter.

    Older derived apps keep every heartbeat in one 100-row window. This reader
    keeps the same four codes and a 200-row window without replacing that module.
    """
    codes = {"install_ok", "update_ok", "rollback", "install_failed"}
    events = deque(maxlen=200)
    try:
        stream = path.open(encoding="utf-8", errors="replace")
    except OSError:
        return []
    with stream:
        for line in stream:
            fields = line.rstrip("\n").split("\t")
            if len(fields) not in (3, 4):
                continue
            timestamp, code, sha = fields[:3]
            if code not in codes or SHA.fullmatch(sha) is None:
                continue
            try:
                stamp = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
            except ValueError:
                continue
            if stamp.tzinfo is None:
                continue
            events.append({"at": stamp.isoformat(), "code": code, "sha": sha})
    return list(reversed(events))


def release_note_from_contents(payload):
    """One release note from a forge contents object. Never follow a download URL."""
    if isinstance(payload, list) or not isinstance(payload, dict):
        return None
    encoding = payload.get("encoding")
    if encoding not in {None, "base64"}:
        return None
    raw = payload.get("content")
    if not isinstance(raw, str) or not raw.strip():
        return None
    size = payload.get("size")
    if type(size) is int and not 0 < size <= 1_000_000:
        return None
    try:
        text = base64.b64decode("".join(raw.split()), validate=True)
    except (ValueError, TypeError):
        return None
    if not text or len(text) > 1_000_000 or b"\x00" in text:
        return None
    try:
        notes = json.loads(text)
    except (json.JSONDecodeError, ValueError, TypeError):
        return None
    first = notes[0] if isinstance(notes, list) and notes else None
    if not isinstance(first, dict):
        return None
    version = first.get("version")
    title = first.get("title") if isinstance(first.get("title"), str) else ""
    if not isinstance(version, str) or VERSION.fullmatch(version) is None:
        return None
    return {"version": version, "title": title[:300]}


def runtime_mode():
    """Long-term mode from this checkout. Missing means today's dual behavior.

    The foundation host ignores the field. Directory layout is not a mode.
    """
    if os.getenv("APP_BASE_PREVIEW") == "1":
        return ""
    try:
        obj = json.loads(METADATA.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return ""
    mode = obj.get("runtime_mode") if isinstance(obj, dict) else None
    return mode if mode in {"single", "dual"} else ""


def preview_station_absent(checkout=None):
    """True when this checkout is main and no sibling preview checkout is installed.

    A missing directory is not a failed deploy. The preview updater never
    starts, so its failure hold and rollback do not run.
    """
    root = Path(checkout) if checkout is not None else APP_ROOT
    try:
        if root.is_symlink() or not root.is_dir():
            return False
        if root.name.endswith("-preview"):
            return False
        # The foundation checkout has no app metadata. Only an installed
        # derived app can be missing its sibling preview station.
        identity = root / ".app-init.json"
        if not (identity.is_file() and not identity.is_symlink()):
            return False
        sibling = root.with_name(root.name + "-preview")
        if sibling.is_symlink():
            return False
        meta = sibling / ".app-init.json"
        return not (sibling.is_dir() and meta.is_file() and not meta.is_symlink())
    except OSError:
        return False


def attach_preview_release(projection, preview_sha, read_note, main_sha=None):
    """Show a derived app's preview note without enabling acceptance.

    The running release list stays the checkout's own notes. A candidate row
    needs the preview tip and the version recorded on that commit. A published
    main SHA is recorded without an acceptance decision; a missing receipt
    stays unverified and is not backfilled.
    """
    if not isinstance(projection, dict):
        return projection
    acceptance = projection.get("acceptance")
    if not isinstance(acceptance, dict) or acceptance.get("enabled") is True:
        return projection
    if valid_sha(main_sha) and not valid_sha(acceptance.get("main_sha")):
        acceptance["main_sha"] = main_sha
    if not valid_sha(preview_sha):
        return projection
    if valid_sha(acceptance.get("preview_sha")):
        return projection
    try:
        note = read_note(preview_sha) if callable(read_note) else None
    except (OSError, ValueError, TypeError, KeyError):
        note = None
    if not isinstance(note, dict) or VERSION.fullmatch(str(note.get("version") or "")) is None:
        return projection
    acceptance["preview_sha"] = preview_sha
    versions = projection.get("versions_by_sha")
    if not isinstance(versions, dict):
        versions = {}
        projection["versions_by_sha"] = versions
    versions.setdefault(preview_sha, note["version"])
    updates = projection.get("candidate_updates")
    if not isinstance(updates, dict):
        updates = {}
        projection["candidate_updates"] = updates
    updates.setdefault(preview_sha, {
        "version": note["version"],
        "title": note.get("title") or "最新 Preview 候选",
    })
    return projection


def _mark_merged_preview(row, preview_tip):
    """A reconciled preview delivery stays delivered after the forge PR closes."""
    if row.get("merge_state") != "merged" or row.get("delivered_preview") is True:
        return
    if not valid_sha(preview_tip):
        return
    subject = row.get("merge_sha") if valid_sha(row.get("merge_sha")) else row.get("head")
    if not valid_sha(subject):
        return
    from app import release_acceptance
    try:
        if release_acceptance.contains(subject, preview_tip):
            row["delivered_preview"] = True
    except (OSError, ValueError, KeyError, TypeError, release_acceptance.AcceptanceError):
        return


def project_snapshot(data=None, *, running_sha=None):
    """Derive expensive publication/deployment evidence in a sync worker.

    This function may consult the Forge or execute bounded local Git commands.
    Ordinary GET routes must use ``snapshot`` instead.
    """
    data = read_snapshot(data)
    data.pop("projection_stale", None)
    current = target()
    dt = instant(data.get("synced_at"))
    if current is None or dt is None or not isinstance(data.get("prs"), list):
        return data
    events = _deployment_rows(operations.OPERATIONS_LOG)
    running = running_sha if isinstance(running_sha, str) else os.getenv("APP_RUNNING_SHA", "unknown")
    from app import release_acceptance
    evidence = data.get("release_evidence", {}) if current == (REPO, "preview") else {}
    published = data.get("published_commits", {}) if current == (REPO, "preview") else {}
    main_sha = None
    main_error = "InvalidMainReference"
    acceptance_receipt = None
    if current == (REPO, "preview"):
        try:
            main_sha = release_acceptance.ref("main")
        except (OSError, ValueError, KeyError, TypeError, release_acceptance.AcceptanceError) as exc:
            main_error = _publication_error(exc)
            main_sha = None
        if valid_sha(main_sha):
            try:
                acceptance_receipt = release_acceptance.load_receipt(main_sha)
            except release_acceptance.AcceptanceError:
                acceptance_receipt = None
    running_sha = running if valid_sha(running) else None
    relation_unknown = False
    for row in data["prs"]:
        row.pop("publication_error", None)
        reason = main_error if not valid_sha(main_sha) else "InvalidPullRequestSHA"
        sha = row.get("merge_sha")
        if row.get("merge_state") == "merged":
            if current != (REPO, "preview"):
                derived_main = data.get("published_main_sha")
                if valid_sha(sha) and valid_sha(derived_main):
                    try:
                        relation = release_acceptance.contains(sha, derived_main)
                    except (OSError, ValueError, KeyError, TypeError, release_acceptance.AcceptanceError):
                        relation = row.get("published_in_main") if type(row.get("published_in_main")) is bool else False
                else:
                    relation = row.get("published_in_main") if type(row.get("published_in_main")) is bool else False
            elif (valid_sha(sha) and valid_sha(main_sha) and data.get("published_main_sha") == main_sha
                  and published.get(sha) is True):
                relation = True
            elif valid_sha(sha) and sha == main_sha:
                relation = True
            elif valid_sha(sha) and valid_sha(main_sha):
                try:
                    relation = release_acceptance.contains(sha, main_sha)
                except (OSError, ValueError, KeyError, TypeError, release_acceptance.AcceptanceError) as exc:
                    relation = None
                    reason = _publication_error(exc)
            else:
                relation = None
            row["published_in_main"] = relation
            row["published_in_main_state"] = ("published" if relation is True else
                                               "not_published" if relation is False else "unknown")
            relation_unknown = relation_unknown or (current == (REPO, "preview") and relation is None)
            if (relation is True and isinstance(acceptance_receipt, dict)
                    and acceptance_receipt.get("decision") == "accepted"
                    and isinstance(acceptance_receipt.get("at"), str)):
                # A release acceptance covers every merged PR contained in the
                # accepted candidate, not only the PR whose HEAD was tested last.
                row["acceptance"] = {"decision": "accepted", "at": acceptance_receipt["at"],
                                     "issue": acceptance_receipt.get("issue"),
                                     "candidate_sha": main_sha}
        else:
            # Direct-push delivery leaves the PR open. collect() records
            # whether the current Main/Preview already contains its head.
            row["delivered_preview"] = bool(row.get("delivered_preview") is True)
            if current == (REPO, "preview"):
                relation = None
                if valid_sha(row.get("head")) and valid_sha(main_sha):
                    try:
                        relation = release_acceptance.contains(row["head"], main_sha)
                    except (OSError, ValueError, KeyError, TypeError, release_acceptance.AcceptanceError) as exc:
                        relation = None
                        reason = _publication_error(exc)
                row["published_in_main"] = relation
                row["published_in_main_state"] = ("published" if relation is True else
                                                   "not_published" if relation is False else "unknown")
                relation_unknown = relation_unknown or relation is None
            else:
                derived_main = data.get("published_main_sha")
                head = row.get("head")
                relation = None
                if valid_sha(head) and valid_sha(derived_main):
                    try:
                        relation = release_acceptance.contains(head, derived_main)
                    except (OSError, ValueError, KeyError, TypeError, release_acceptance.AcceptanceError):
                        relation = None
                if relation is None:
                    row["published_in_main"] = bool(row.get("published_in_main") is True)
                else:
                    row["published_in_main"] = relation is True
                    row["published_in_main_state"] = ("published" if relation is True else "not_published")
        if row.get("published_in_main_state") == "unknown":
            row["publication_error"] = reason
        if (current == (REPO, "preview")
                and (row.get("merge_state") == "merged" or row.get("published_in_main") is True)
                and (valid_sha(sha) or valid_sha(row.get("head")))):
            row["release_acceptance_enabled"] = True
            saved = evidence.get(sha, {}) if valid_sha(sha) else {}
            if saved.get("decision") == "accepted" and saved.get("test_head") != row.get("head"):
                saved = {}
            local = release_acceptance.local_decision(sha, row.get("head"))
            if local and (not saved or saved.get("decision") != local.get("decision")):
                saved = local
            # An accepted Main release covers direct-delivered PRs whose head is
            # already contained in Main, even if they remain open and have no
            # per-PR merge receipt.
            if not saved and isinstance(acceptance_receipt, dict)                     and acceptance_receipt.get("decision") == "accepted"                     and row.get("published_in_main") is True                     and isinstance(acceptance_receipt.get("at"), str):
                saved = {"decision": "accepted", "at": acceptance_receipt["at"],
                         "issue": acceptance_receipt.get("issue"), "candidate_sha": main_sha}
            if not saved and isinstance(row.get("acceptance"), dict):
                saved = row["acceptance"]
            row["acceptance"] = saved
        delivered = (row.get("merge_state") == "merged" or row.get("delivered_preview") is True
                     or row.get("published_in_main") is True)
        deployment_ref = sha if valid_sha(sha) else row.get("head") if delivered and valid_sha(row.get("head")) else None
        event = next((item for item in events if deployment_ref and item["sha"] == deployment_ref), None)
        running_event = next((item for item in events if running_sha and item["sha"] == running_sha
                              and item["code"] in {"install_ok", "update_ok"}), None)
        deployed_by_running = False
        if delivered and valid_sha(deployment_ref) and running_sha and running_event:
            try:
                deployed_by_running = release_acceptance.contains(deployment_ref, running_sha)
            except (OSError, ValueError, KeyError, TypeError, release_acceptance.AcceptanceError):
                deployed_by_running = False
        installed = event is not None and event["code"] in {"install_ok", "update_ok"}
        if not delivered:
            deploy_state = "not_merged"
        elif deployed_by_running or (deployment_ref == running and installed):
            deploy_state = "running"
        elif installed:
            deploy_state = "deployed"
        elif event is not None:
            deploy_state = "failed"
        else:
            deploy_state = "unverified"
        deployment = {
            "state": deploy_state,
            "at": running_event["at"] if deployed_by_running and running_event else event["at"] if event else None,
        }
        if (deploy_state == "unverified" and delivered and preview_station_absent()
                and runtime_mode() != "single"):
            deployment["blocked_reason"] = "preview_environment_absent"
        row["deployment"] = deployment
        _mark_merged_preview(row, data.get("preview_sha"))
    data["projection_stale"] = relation_unknown
    active_stamp = instant(data.get("active_synced_at"))
    stale = ((datetime.now(timezone.utc) - dt).total_seconds() > 600 or relation_unknown)
    if active_stamp:
        stale = stale or (datetime.now(timezone.utc) - active_stamp).total_seconds() > 120
    return {**data, "running_sha": running if valid_sha(running) else None,
            "can_release_draft": current == (REPO, "preview"),
            "stale": stale}


def snapshot(data=None):
    """Read a validated persisted projection; never contact Forge or Git."""
    return read_snapshot(data)

def merge_observations(history, active):
    """Merge by PR identity and observation time, not batch completion.

    An older history scan can finish after a newer active scan. Missing rows
    are never evidence of deletion; an explicit newer observation replaces
    a row, including its exact candidate test evidence.
    """
    rows = {}
    stamps = {}
    for source in (history, active):
        for row in source.get("prs", []):
            number = row["number"]
            seen = instant(row.get("observed_at")) or instant(source.get("scan_started_at")) or instant(source.get("synced_at"))
            changed = instant(row.get("github_updated_at"))
            # GitHub update time orders metadata; observation time orders
            # statuses even when GitHub PR updated_at did not change.
            order = (changed or datetime.min.replace(tzinfo=timezone.utc),
                     seen or datetime.min.replace(tzinfo=timezone.utc))
            if number not in rows or order >= stamps[number]:
                rows[number] = {**row, **({"observed_at": seen.isoformat()} if seen else {})}
                stamps[number] = order
    return sorted(rows.values(), key=lambda p: p["number"], reverse=True)


def merge_active_snapshot(data):
    """Merge active observations into validated history without live projection."""
    current = target()
    try:
        raw = json.loads((CACHE.parent / "pr-active.json").read_text())
        stamp = instant(raw["synced_at"])
        if not current or (raw["repository"],raw["branch"]) != current or not stamp:
            return data
        history_stamp = instant(data.get("synced_at"))
        if data.get("repository") not in (None,current[0]) or data.get("branch") not in (None,current[1]):
            return data
        rows = merge_observations(data, raw)
        latest = max(stamp, history_stamp) if history_stamp else stamp
        return {**data, "repository":current[0], "branch":current[1],
                "synced_at":latest.isoformat(), "prs":rows,
                "active_synced_at":raw["synced_at"],
                "history_synced_at":data.get("synced_at")}
    except (OSError, ValueError, TypeError, KeyError):
        return data


def active_snapshot(data):
    """Merge and project observations for background synchronization only."""
    return project_snapshot(merge_active_snapshot(data))
