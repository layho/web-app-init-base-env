"""One repair issue for one terminal exact-candidate failure or one plan conflict.

Does not merge, publish, overwrite a file, or skip a conflict.
"""
import hashlib
import json
import re
from urllib.error import HTTPError, URLError
from urllib.request import Request, build_opener, ProxyHandler

import upgrade_pr as upgrade

MARKER = "upgrade-failure-head:"
CONFLICT_MARKER = "upgrade-conflict:"
RESOLVED_MARKER = "upgrade-conflict-resolved:"
LABEL = "preview-demand"
MAX_ATTEMPTS = 2
_AUTH_PRIORITY = (
    "deletion_authorization_required",
    "host_identity_authorization_required",
    "host_change_authorization_required",
    "app_config_authorization_required",
    "manual_review_required",
)
_EXIT = re.compile(r"##\[error\]Process completed with exit code ([1-9][0-9]{0,2})\.")
_MODULE = re.compile(r"No module named ['\"](deploy(?:\.[A-Za-z_][A-Za-z0-9_]{0,40}){0,4})['\"]")
_NODE = re.compile(
    r"FAILED (tests/[A-Za-z0-9_./]{1,140}\.py"
    r"(?:::[A-Za-z_][A-Za-z0-9_]{0,80}){1,3}(?:\[[A-Za-z0-9_-]{1,40}\])?)")
_OWNED = re.compile(
    r"(?i)(?:^|[^\w])((?:app_modules|frontend/src/app-modules|src/app-modules|migrations/modules)/"
    r"[A-Za-z0-9_./-]{1,180}\.(?:mjs|mts|tsx|jsx|sql|py|ts|js))(?![\w.])")
_RECEIPT_REASONS = {"missing_public_module", "application_owned_failure", "managed_candidate_failure"}
_RECEIPT = re.compile(
    r"run=([1-9][0-9]{0,11}) job=exact-candidate "
    r"head=([0-9a-f]{40}) base=([0-9a-f]{40}) merge=([0-9a-f]{40}) tree=([0-9a-f]{40})")
_PHASE = {"41": "pytest-failed", "42": "compile-failed", "43": "frontend-failed"}
_PATH = re.compile(
    r"/commits/[0-9a-f]{40}/statuses\?limit=50&page=[1-8]"
    r"|/actions/runs/[1-9][0-9]{0,11}/jobs"
    r"|/actions/jobs/[1-9][0-9]{0,11}/logs"
    r"|/labels\?limit=50&page=[1-8]"
    r"|/issues\?state=all&type=issues&limit=50&page=[1-8]"
    r"|/issues/[1-9][0-9]{0,11}"
    r"|/issues")


def _read_tail(response, limit=300_000, cap=8 * 1024 * 1024):
    """Keep the end of a job log. The failure summary is written after the body."""
    kept = b""
    total = 0
    while True:
        block = response.read(65536)
        if not block:
            break
        total += len(block)
        if total > cap:
            raise ValueError("Upgrade failure log truncated")
        kept = (kept + block)[-limit:]
    return kept.decode("utf-8", "replace")


def _allowed(repo, path, method, app_repo):
    if not isinstance(repo, str) or not upgrade.REPO.fullmatch(repo):
        return False
    if repo != app_repo and repo != upgrade.FOUNDATION:
        return False
    if not isinstance(path, str) or not _PATH.fullmatch(path):
        return False
    if path == "/issues":
        return method == "POST"
    if method == "PATCH" and re.fullmatch(r"/issues/[1-9][0-9]{0,11}", path):
        return True
    return method == "GET"


def _http(repo, path, method="GET", payload=None, *, text=False, app_repo=None):
    if not _allowed(repo, path, method, app_repo):
        raise ValueError("Unsupported upgrade failure endpoint")
    base = upgrade.forge_settings()[1]
    data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode()
    request = Request(base + "/repos/" + repo + path, data=data, method=method,
                      headers={"Authorization": "token " + upgrade.read_token(),
                               "Accept": "text/plain" if text else "application/json",
                               "Content-Type": "application/json",
                               "User-Agent": "foundation-upgrade-failure"})
    opener = build_opener(ProxyHandler({}), upgrade.NoRedirect())
    try:
        with opener.open(request, timeout=20) as response:
            if text:
                return _read_tail(response)
            raw = response.read(2 * 1024 * 1024 + 1)
    except (HTTPError, URLError, OSError, UnicodeError, ValueError):
        raise ValueError("Upgrade failure API unavailable") from None
    if len(raw) > 2 * 1024 * 1024:
        raise ValueError("Oversized upgrade failure response")
    try:
        return json.loads(raw) if raw else {}
    except (UnicodeError, json.JSONDecodeError):
        raise ValueError("Upgrade failure response invalid") from None


def failure_receipt(log):
    """Structured fields from one exact-candidate log. The log is not retained."""
    if not isinstance(log, str) or not log or len(log) > 300_000:
        return None
    codes = _EXIT.findall(log)
    if len(codes) != 1 or codes[0] not in _PHASE:
        return None
    modules, tests = [], []
    for name in _MODULE.findall(log):
        if name not in modules and len(modules) < 8:
            modules.append(name)
    for node in _NODE.findall(log):
        if node not in tests and len(tests) < 12:
            tests.append(node)
    phase = _PHASE[codes[0]]
    found = []
    for path in _OWNED.findall(log):
        if path not in found and len(found) < 8:
            found.append(path)
    owned = [path for path in found if not any(
        other != path and other.lower().endswith("/" + path.lower()) for other in found)]
    if any(name == "deploy" or name.startswith("deploy.") for name in modules):
        owner, reason = "foundation", "missing_public_module"
    elif owned:
        owner, reason = "application", "application_owned_failure"
        for path in owned:
            if path not in tests and len(tests) < 12:
                tests.append(path)
    else:
        owner, reason = "foundation", "managed_candidate_failure"
    return {"exit_code": codes[0], "phase": phase, "modules": modules,
            "tests": tests, "owner": owner, "reason": reason}


def _kept_reason(previous):
    if not isinstance(previous, dict):
        return None
    for key in ("receipt_reason", "reason"):
        value = previous.get(key)
        if value in _RECEIPT_REASONS:
            return value
    return None


def _stored_receipt(previous, head):
    """A later stop for this head keeps a receipt that was already parsed."""
    if not isinstance(previous, dict) or previous.get("candidate_head") != head:
        return {}
    kept = _kept_reason(previous)
    module = previous.get("failure_module")
    exit_code = previous.get("repair_exit")
    if kept is None and not isinstance(module, str) and not isinstance(exit_code, str):
        return {}
    fields = {}
    if previous.get("repair_owner") in {"foundation", "application"}:
        fields["repair_owner"] = previous["repair_owner"]
    if isinstance(module, str):
        fields["failure_module"] = module
    if isinstance(exit_code, str):
        fields["repair_exit"] = exit_code
    if kept:
        fields["receipt_reason"] = kept
    return fields


def _attempts(previous, head):
    if not isinstance(previous, dict) or previous.get("candidate_head") != head:
        return 0
    value = previous.get("repair_attempts")
    return value if type(value) is int and 0 <= value <= MAX_ATTEMPTS else 0


def _known(previous, head):
    if not isinstance(previous, dict) or previous.get("candidate_head") != head:
        return None
    number, repo = previous.get("repair_issue"), previous.get("repair_repository")
    if type(number) is not int or number <= 0 or not isinstance(repo, str) or not upgrade.REPO.fullmatch(repo):
        return None
    return repo, number


def _collect(transport, repo, prefix):
    """Every page, or None when a short page might still hide a later row."""
    def fetch(page):
        body = transport("GET", repo, prefix + str(page))
        return body, None

    return upgrade.complete_pages(fetch)


def _pages(transport, repo, prefix):
    return _collect(transport, repo, prefix)


def _text_has(row, token):
    """Match the marker only as its own line, not inside a file path."""
    text = (row.get("title") or "") + "\n" + (row.get("body") or "")
    return token in text.split("\n")


def _marker(row, head):
    return _text_has(row, MARKER + " " + head)


def _label_id(transport, repo):
    rows = _collect(transport, repo, "/labels?limit=50&page=")
    if rows is None:
        return "incomplete"
    found = [item["id"] for item in rows if item.get("name") == LABEL
             and type(item.get("id")) is int and item["id"] > 0]
    return found[0] if len(found) == 1 else None


def _issue_state(row):
    state = row.get("state")
    if state == "open" and row.get("pull_request") in (None,):
        return "open"
    if state == "closed" and row.get("pull_request") in (None,):
        return "closed"
    return None


def _find_token(transport, repo, token, *, skip=None):
    rows = _pages(transport, repo, "/issues?state=all&type=issues&limit=50&page=")
    if rows is None:
        return "incomplete", None
    matches = [row for row in rows if _text_has(row, token) and _issue_state(row)
               and not (callable(skip) and skip(row))]
    open_rows = [row for row in matches if _issue_state(row) == "open"]
    if len(open_rows) == 1 and type(open_rows[0].get("number")) is int:
        return "open", open_rows[0]["number"]
    if len(open_rows) > 1:
        return "duplicate", None
    closed = [row for row in matches if _issue_state(row) == "closed"]
    if closed:
        number = closed[0].get("number")
        return "closed", number if type(number) is int else None
    return "absent", None


def _find_conflict(transport, repo, fingerprint):
    """A scheduler-retired fingerprint is not a live or human-closed conflict."""
    done = RESOLVED_MARKER + " " + fingerprint
    return _find_token(transport, repo, CONFLICT_MARKER + " " + fingerprint,
                       skip=lambda row: _text_has(row, done))


def _find(transport, repo, head):
    return _find_token(transport, repo, MARKER + " " + head)


def _body(app_repo, number, head, app_sha, target, receipt, run):
    owner = receipt["owner"]
    if owner == "foundation":
        step = ("责任在基座仓库。在基座源码修复该公共缺陷，走现有 preview 精确候选和正式发布授权。"
                "不要手推 main，不要改应用业务代码或业务数据，不要复用这次失败回执。"
                "正式 main 更新后，升级调度器会关闭过期候选并生成新候选重测。"
                "若该修复已经在基座 preview，不要另开一套重复改动。")
    else:
        step = ("责任在应用仓库。只修复应用自身冲突，不要改基座公共代码，不要删除或更改升级授权。"
                "修复进入应用 main 后，调度器重新规划候选并执行精确测试。")
    lines = [
        MARKER + " " + head,
        "run: " + run,
        "exit: " + receipt["exit_code"],
        "phase: " + receipt["phase"],
        "owner: " + owner,
        "reason: " + receipt["reason"],
        "repository: " + app_repo,
        "pull: " + str(number),
        "base: " + app_sha,
        "target: " + target,
        "modules: " + (", ".join(receipt["modules"]) or "none"),
        "tests: " + (", ".join(receipt["tests"]) or "none"),
        step,
    ]
    return "\n".join(lines)


def _linked(owner, reason, number, repair_repo, head, attempts, module, exit_code):
    return {"state": "upgrade_repair_linked", "reason": reason, "receipt_reason": reason,
            "next_action": "wait_for_repair", "repair_owner": owner, "repair_issue": number,
            "repair_repository": repair_repo, "candidate_head": head, "repair_attempts": attempts,
            "failure_module": module, "repair_exit": exit_code}


def _review(reason, head, attempts, **extra):
    item = {"state": "upgrade_review_required", "reason": reason, "next_action": "review",
            "candidate_head": head, "repair_attempts": attempts, "repair_owner": "unknown"}
    item.update(extra)
    return item


def _statuses(transport, repo, head):
    return _collect(transport, repo, "/commits/" + head + "/statuses?limit=50&page=")


def _run_of(rows, head, app_sha):
    exact = [row for row in rows if row.get("context") == "delivery-ci/exact-candidate"]
    if not exact or any(type(row.get("id")) is not int for row in exact):
        return None
    latest = max(exact, key=lambda row: row["id"])
    state = latest.get("status") or latest.get("state")
    if state not in {"failure", "error"}:
        return None
    match = _RECEIPT.search(latest.get("description") or "")
    if match is None:
        return None
    run, got_head, base, _merge, _tree = match.groups()
    if got_head != head or base != app_sha:
        return None
    return run


def _log(transport, repo, run):
    body = transport("GET", repo, "/actions/runs/" + run + "/jobs")
    jobs = body.get("jobs") if isinstance(body, dict) else None
    if not isinstance(jobs, list):
        return None
    exact = [job for job in jobs if isinstance(job, dict) and job.get("name") == "exact-candidate"
             and job.get("conclusion") == "failure" and type(job.get("id")) is int and 0 < job["id"] <= 10**12]
    if len(exact) != 1:
        return None
    return transport("GET", repo, "/actions/jobs/" + str(exact[0]["id"]) + "/logs")


def reconcile(app_repo, number, head, app_sha, target, previous, *, transport=None):
    """Link one open repair issue, or stop when the same head cannot be recovered."""
    if not upgrade.SHA.fullmatch(head) or not upgrade.SHA.fullmatch(app_sha) or not upgrade.SHA.fullmatch(target):
        raise ValueError("Invalid upgrade failure identity")
    if type(number) is not int or number <= 0 or not upgrade.REPO.fullmatch(app_repo):
        raise ValueError("Invalid upgrade failure target")
    attempts = _attempts(previous, head)
    if transport is None:
        def transport(method, repo, path, payload=None):
            return _http(repo, path, method, payload, text=path.endswith("/logs"), app_repo=app_repo)
    known = _known(previous, head)
    if attempts >= MAX_ATTEMPTS and known is None:
        return _review("repair_attempt_limit", head, attempts, **_stored_receipt(previous, head))
    if known is not None:
        owner = previous.get("repair_owner") if previous.get("repair_owner") in {"foundation", "application"} else "unknown"
        identity = {"repair_owner": owner, "repair_issue": known[1], "repair_repository": known[0],
                    "failure_module": previous.get("failure_module"), "repair_exit": previous.get("repair_exit")}
        kept = _kept_reason(previous)
        if kept:
            identity["receipt_reason"] = kept
        try:
            row = transport("GET", known[0], "/issues/" + str(known[1]))
        except ValueError:
            if attempts >= MAX_ATTEMPTS:
                return _review("repair_read_failed", head, attempts, **identity)
            nxt = attempts + 1
            if nxt >= MAX_ATTEMPTS:
                return _review("repair_read_failed", head, nxt, **identity)
            return {"state": "error", "reason": "repair_read_failed", "next_action": "retry",
                    "candidate_head": head, "repair_attempts": nxt, **identity}
        if not isinstance(row, dict) or row.get("pull_request") is not None or not _marker(row, head):
            return _review("repair_issue_unreadable", head, attempts, **identity)
        if row.get("state") == "open":
            return _linked(owner, kept or "managed_candidate_failure",
                           known[1], known[0], head, attempts, previous.get("failure_module"),
                           previous.get("repair_exit"))
        if row.get("state") == "closed":
            return _review("repair_closed_unresolved", head, attempts, **identity)
        return _review("repair_issue_unreadable", head, attempts, **identity)
    try:
        rows = _statuses(transport, app_repo, head)
        run = _run_of(rows, head, app_sha) if rows is not None else None
        log = _log(transport, app_repo, run) if run else None
        receipt = failure_receipt(log) if isinstance(log, str) else None
    except ValueError:
        nxt = attempts + 1
        stored = _stored_receipt(previous, head)
        if nxt >= MAX_ATTEMPTS:
            return _review("repair_read_failed", head, nxt, **stored)
        retry = {"state": "error", "reason": "repair_read_failed", "next_action": "retry",
                 "candidate_head": head, "repair_attempts": nxt, "repair_owner": "unknown"}
        retry.update(stored)
        return retry
    if receipt is None:
        return _review("exact_candidate_log_unreadable", head, attempts, **_stored_receipt(previous, head))
    repair_repo = upgrade.FOUNDATION if receipt["owner"] == "foundation" else app_repo
    module = receipt["modules"][0] if receipt["modules"] else None
    receipt_fields = {"repair_owner": receipt["owner"], "failure_module": module,
                      "repair_exit": receipt["exit_code"], "receipt_reason": receipt["reason"]}
    try:
        kind, issue = _find(transport, repair_repo, head)
        if kind == "open":
            return _linked(receipt["owner"], receipt["reason"], issue, repair_repo, head, attempts, module, receipt["exit_code"])
        if kind == "closed":
            return _review("repair_closed_unresolved", head, attempts, repair_issue=issue,
                           repair_repository=repair_repo, **receipt_fields)
        if kind != "absent":
            return _review("issue_search_incomplete" if kind == "incomplete" else "repair_issue_ambiguous",
                           head, attempts, **receipt_fields)
        label = _label_id(transport, repair_repo)
        if label == "incomplete":
            return _review("label_search_incomplete", head, attempts, **receipt_fields)
        if label is None:
            return _review("repair_label_missing", head, attempts, **receipt_fields)
        if attempts >= MAX_ATTEMPTS:
            return _review("repair_attempt_limit", head, attempts, **receipt_fields)
        created = transport("POST", repair_repo, "/issues", {
            "title": "升级精确候选失败 " + head[:12],
            "body": _body(app_repo, number, head, app_sha, target, receipt, run),
            "labels": [label]})
    except ValueError:
        nxt = attempts + 1
        if nxt >= MAX_ATTEMPTS:
            return _review("repair_create_failed", head, nxt, **receipt_fields)
        return {"state": "error", "reason": "repair_create_failed", "next_action": "retry",
                "candidate_head": head, "repair_attempts": nxt, **receipt_fields}
    created_number = created.get("number") if isinstance(created, dict) else None
    if type(created_number) is not int or created_number <= 0 or created.get("state") != "open":
        return _review("repair_create_failed", head, attempts + 1, **receipt_fields)
    return _linked(receipt["owner"], receipt["reason"], created_number, repair_repo, head,
                   attempts + 1, module, receipt["exit_code"])


def _plain_conflict_path(path):
    """Reject controls so a path cannot add lines to the repair-issue body."""
    if not isinstance(path, str) or not path or len(path) > 180:
        return False
    if path.startswith("/") or ".." in path.split("/"):
        return False
    if "upgrade-conflict:" in path or "upgrade-failure-head:" in path:
        return False
    for char in path:
        code = ord(char)
        if code < 32 or code == 127 or code in (0x85, 0x2028, 0x2029):
            return False
    return True


def classify_blocked(path, action, reason, deleted=False):
    """Classify one planner block without reading or changing the file.

    A manage.sh edit the safe merge refuses is a foundation repair task, not a
    permanent human review. Deletions, migrations, and protected application
    config stay unauthorized until a person approves them. The returned reason
    is a stable code, not file content.
    """
    if not isinstance(path, str) or action not in {"conflict", "review"}:
        return None
    if not _plain_conflict_path(path):
        return None
    protected = path in upgrade.planner.PROTECTED
    # The safe branch, preview-origin, and app-fetch merge never reaches this
    # function. Any other live manage.sh difference is one repair task so the
    # upgrade does not stop for a person. Deleting the file is still an authorization.
    if path == "deploy/macmini/manage.sh" and deleted is not True:
        return {"path": path, "action": action, "class": "public", "owner": "foundation",
                "disposition": "repair", "reason": "host_script_conflict"}
    if protected or action == "review" or path.startswith(("deploy/macmini/", "migrations/")):
        # The planner uses one phrase for host edits, migrations, and deletions.
        # Only an absent target blob is a deletion.
        if deleted is True:
            code = "deletion_authorization_required"
        elif protected:
            code = "app_config_authorization_required"
        elif path.startswith(("deploy/macmini/", "migrations/")):
            code = "host_change_authorization_required"
        else:
            code = "manual_review_required"
        kind = "config" if protected else "sensitive"
        return {"path": path, "action": action, "class": kind, "owner": "operator",
                "disposition": "authorize", "reason": code}
    if upgrade.planner.app_owned(path):
        return {"path": path, "action": action, "class": "business", "owner": "application",
                "disposition": "repair", "reason": "application_owned_conflict"}
    if path == "app/verify.py":
        return {"path": path, "action": action, "class": "business", "owner": "application",
                "disposition": "repair", "reason": "application_verifier_conflict"}
    return {"path": path, "action": action, "class": "public", "owner": "foundation",
            "disposition": "repair", "reason": "public_file_conflict"}


def _file_reasons(items):
    return [{"path": item["path"], "action": item["action"], "reason": item["reason"]} for item in items]


def _classified(blocked):
    """Return classified rows and whether any row was rejected.

    An illegal path or a non-dict does not erase a deletion, host script, or
    migration that did classify. ``None`` means the list itself is unusable
    or nothing in it classified.
    """
    if not isinstance(blocked, list) or not blocked or len(blocked) > 500:
        return None, False
    items = []
    rejected = False
    for entry in blocked:
        if not isinstance(entry, dict):
            rejected = True
            continue
        item = classify_blocked(entry.get("path"), entry.get("action"), entry.get("reason"),
                                deleted=entry.get("deleted") is True)
        if item is None:
            rejected = True
            continue
        items.append(item)
    if not items:
        return None, True
    return items, rejected


def _authorization(items):
    """A sensitive file blocks the whole plan and does not open a repair issue."""
    chosen = next(code for code in _AUTH_PRIORITY if any(item["reason"] == code for item in items))
    return {"state": "blocked", "reason": chosen, "next_action": "review",
            "repair_owner": "operator", "repair_issue": None, "repair_repository": None,
            "candidate_head": None, "repair_attempts": 0, "file_reasons": _file_reasons(items)}


def _conflict_key(app_repo, items):
    rows = [app_repo]
    for item in sorted(items, key=lambda row: (row["path"], row["action"], row["reason"])):
        rows.append("\t".join((item["path"], item["action"], item["reason"], item["owner"])))
    return hashlib.sha256("\n".join(rows).encode()).hexdigest()


def _conflict_owner(items):
    owners = {item["owner"] for item in items}
    if owners == {"application"}:
        reason = ("application_verifier_conflict"
                  if all(item["reason"] == "application_verifier_conflict" for item in items)
                  else "application_owned_conflict")
        return "application", reason
    if owners == {"foundation"}:
        if all(item["reason"] == "host_script_conflict" for item in items):
            return "foundation", "host_script_conflict"
        return "foundation", "public_file_conflict"
    return "foundation", "mixed_file_conflict"


def _conflict_body(app_repo, app_sha, target, fingerprint, owner, items):
    lines = [CONFLICT_MARKER + " " + fingerprint, "owner: " + owner,
             "repository: " + app_repo, "base: " + app_sha, "target: " + target, "files:"]
    for item in items:
        lines.append("- " + item["path"] + " class=" + item["class"]
                     + " owner=" + item["owner"] + " reason=" + item["reason"])
    if owner == "application":
        lines.append("责任在应用仓库。只修复列出的应用文件，不要改基座公共代码，不要更改升级授权、实例身份或业务数据。")
        lines.append("修复进入应用 main 后，调度器会重新规划。同一冲突只保留这一个任务。")
    else:
        lines.append("责任在基座仓库。在基座公共升级逻辑中把列出的公共冲突变成可以安全自动合并的结果。")
        lines.append("不要手推 main，不要覆盖应用身份、业务代码或业务数据，不要删除文件。")
        if any(item["reason"] == "host_script_conflict" for item in items):
            lines.append("manage.sh 未能按现有安全规则自动合并。修复基座冲突处理使升级继续。不要改应用的标签、端口或域名，不要手改应用仓库，不要手合并升级 PR。")
        if any(item["owner"] == "application" for item in items):
            lines.append("class=business 的路径由应用 Agent 在应用仓库修复。基座 Agent 不修改这些路径。")
        lines.append("修复经过现有精确候选并进入正式 main 后，调度器会重新规划并继续升级。同一冲突只保留这一个任务。")
    return "\n".join(lines)


def _resolved_body(body, fingerprint):
    """Swap the live conflict line for the retired line. None is a different issue."""
    if not isinstance(body, str):
        return None
    live = CONFLICT_MARKER + " " + fingerprint
    done = RESOLVED_MARKER + " " + fingerprint
    lines = body.split("\n")
    if live not in lines:
        return body if done in lines else None
    written = False
    out = []
    for line in lines:
        if line != live:
            out.append(line)
            continue
        if not written and done not in lines:
            out.append(done)
            written = True
    return "\n".join(out)


def close_resolved_conflict(repo, number, fingerprint):
    """Close one conflict issue and retire its fingerprint.

    A later plan can open one new issue for the same files. The issue must
    contain this fingerprint. A different issue, a pull request, or a failed
    request is left untouched.
    """
    if (not isinstance(repo, str) or not upgrade.REPO.fullmatch(repo)
            or type(number) is not int or number <= 0
            or not isinstance(fingerprint, str) or not re.fullmatch(r"[0-9a-f]{64}", fingerprint)):
        return False

    def transport(method, target, path, payload=None):
        return _http(target, path, method, payload, app_repo=repo)

    row = transport("GET", repo, "/issues/" + str(number))
    if not isinstance(row, dict) or row.get("pull_request") is not None:
        return False
    body = row.get("body") if isinstance(row.get("body"), str) else ""
    new_body = _resolved_body(body, fingerprint)
    if new_body is None:
        return False
    live = CONFLICT_MARKER + " " + fingerprint
    done = RESOLVED_MARKER + " " + fingerprint
    if row.get("state") == "closed" and done in new_body.split("\n") and live not in body.split("\n"):
        return True
    if row.get("state") not in {"open", "closed"}:
        return False
    payload = {"state": "closed"}
    if new_body != body:
        payload["body"] = new_body
    updated = transport("PATCH", repo, "/issues/" + str(number), payload)
    if not isinstance(updated, dict) or updated.get("state") != "closed":
        return False
    updated_body = updated.get("body") if isinstance(updated.get("body"), str) else ""
    return done in updated_body.split("\n") and live not in updated_body.split("\n")


def _conflict_linked(owner, reason, number, repair_repo, fingerprint, attempts, items):
    return {"state": "upgrade_repair_linked", "reason": reason, "next_action": "wait_for_repair",
            "repair_owner": owner, "repair_issue": number, "repair_repository": repair_repo,
            "candidate_head": fingerprint, "repair_attempts": attempts,
            "file_reasons": _file_reasons(items)}


def _conflict_review(reason, owner, fingerprint, attempts, items, issue=None, repair_repo=None):
    return {"state": "upgrade_review_required", "reason": reason, "next_action": "review",
            "repair_owner": owner, "repair_issue": issue, "repair_repository": repair_repo,
            "candidate_head": fingerprint, "repair_attempts": attempts,
            "file_reasons": _file_reasons(items)}


def _conflict_budget(reason, owner, fingerprint, attempts, items, issue=None, repair_repo=None):
    """A failed read or create counts once. The same conflict stops at two tries."""
    nxt = attempts + 1
    fields = _conflict_review(reason, owner, fingerprint, nxt, items, issue, repair_repo)
    if nxt >= MAX_ATTEMPTS:
        return fields
    fields["state"] = "error"
    fields["next_action"] = "retry"
    return fields


def reconcile_conflict(app_repo, app_sha, target, blocked, previous, *, transport=None, complete=True):
    """Link one repair issue for an ordinary conflict, or say why a person must authorize it.

    The same fingerprint reuses one open issue. A person who closes that issue
    while the conflict remains stops automatic task creation. The scheduler
    retires the marker when the plan leaves the fingerprint, so the same files
    can open one new issue later. A later plan that no longer reports the
    conflict resumes through the normal scheduler tick.
    ``complete=False`` means the caller did not see every blocked path. An
    ordinary-looking prefix then must not open an issue, because a later unseen
    path may be a host script, migration, or deletion.
    """
    items, rejected = _classified(blocked)
    if items is None:
        return {"state": "upgrade_review_required", "reason": "conflict_unclassified",
                "next_action": "review", "repair_owner": "unknown", "repair_issue": None,
                "repair_repository": None, "candidate_head": None, "repair_attempts": 0}
    if any(item["disposition"] == "authorize" for item in items):
        # A deletion, migration, or protected config still blocks the plan.
        # The illegal path is already omitted.
        return _authorization(items)
    if rejected:
        # An ordinary conflict beside an illegal path opens nothing: the
        # illegal row may be hiding another sensitive file. A manage.sh
        # conflict that was actually classified still gets one repair task.
        host_items = [item for item in items if item["reason"] == "host_script_conflict"]
        if not host_items:
            return {"state": "upgrade_review_required", "reason": "conflict_unclassified",
                    "next_action": "review", "repair_owner": "unknown", "repair_issue": None,
                    "repair_repository": None, "candidate_head": None, "repair_attempts": 0}
        items = host_items
    if complete is not True:
        return {"state": "blocked", "reason": "conflict_list_truncated", "next_action": "review",
                "repair_owner": "operator", "repair_issue": None, "repair_repository": None,
                "candidate_head": None, "repair_attempts": 0, "file_reasons": _file_reasons(items)}
    if (not upgrade.SHA.fullmatch(app_sha) or not upgrade.SHA.fullmatch(target)
            or not upgrade.REPO.fullmatch(app_repo)):
        return _conflict_review("conflict_identity_invalid", "unknown", "0" * 40, 0, items)
    owner, reason = _conflict_owner(items)
    repair_repo = app_repo if owner == "application" else upgrade.FOUNDATION
    fingerprint = _conflict_key(app_repo, items)
    attempts = _attempts(previous, fingerprint)
    if transport is None:
        def transport(method, repo, path, payload=None):
            return _http(repo, path, method, payload, app_repo=app_repo)
    known = _known(previous, fingerprint)
    if known is not None and known[0] != repair_repo:
        known = None
    kept_issue = known[1] if known is not None else None
    kept_repo = known[0] if known is not None else None
    if attempts >= MAX_ATTEMPTS:
        return _conflict_review("repair_attempt_limit", owner, fingerprint, attempts, items,
                                kept_issue, kept_repo)
    fields = {"owner": owner, "fingerprint": fingerprint, "attempts": attempts, "items": items}
    if known is not None:
        try:
            row = transport("GET", known[0], "/issues/" + str(known[1]))
        except ValueError:
            return _conflict_budget("repair_read_failed", owner, fingerprint, attempts, items,
                                    known[1], known[0])
        if isinstance(row, dict) and _text_has(row, RESOLVED_MARKER + " " + fingerprint):
            # Retired by the scheduler, so this occurrence must not block a new issue.
            known = None
        elif (not isinstance(row, dict) or row.get("pull_request") is not None
              or not _text_has(row, CONFLICT_MARKER + " " + fingerprint)):
            return _conflict_review("repair_issue_unreadable", owner, fingerprint, attempts, items,
                                    known[1], known[0])
        elif row.get("state") == "open":
            return _conflict_linked(owner, reason, known[1], known[0], fingerprint, attempts, items)
        elif row.get("state") == "closed":
            return _conflict_review("repair_closed_unresolved", owner, fingerprint, attempts, items,
                                    known[1], known[0])
        else:
            return _conflict_review("repair_issue_unreadable", owner, fingerprint, attempts, items,
                                    known[1], known[0])
    try:
        kind, issue = _find_conflict(transport, repair_repo, fingerprint)
        if kind == "open":
            return _conflict_linked(owner, reason, issue, repair_repo, fingerprint, attempts, items)
        if kind == "closed":
            return _conflict_review("repair_closed_unresolved", owner, fingerprint, attempts, items,
                                    issue, repair_repo)
        if kind == "duplicate":
            return _conflict_review("repair_issue_ambiguous", owner, fingerprint, attempts, items)
        if kind != "absent":
            return _conflict_budget("issue_search_incomplete", owner, fingerprint, attempts, items)
        label = _label_id(transport, repair_repo)
        if label == "incomplete":
            return _conflict_budget("label_search_incomplete", owner, fingerprint, attempts, items)
        if label is None:
            return _conflict_budget("repair_label_missing", owner, fingerprint, attempts, items)
    except ValueError:
        return _conflict_budget("repair_read_failed", **fields, issue=None, repair_repo=repair_repo)
    try:
        created = transport("POST", repair_repo, "/issues", {
            "title": "升级冲突待修复 " + fingerprint[:12],
            "body": _conflict_body(app_repo, app_sha, target, fingerprint, owner, items),
            "labels": [label]})
    except ValueError:
        return _conflict_budget("repair_create_failed", **fields, issue=None, repair_repo=repair_repo)
    created_number = created.get("number") if isinstance(created, dict) else None
    if type(created_number) is not int or created_number <= 0 or created.get("state") != "open":
        return _conflict_budget("repair_create_failed", **fields, issue=None, repair_repo=repair_repo)
    return _conflict_linked(owner, reason, created_number, repair_repo, fingerprint, attempts, items)
