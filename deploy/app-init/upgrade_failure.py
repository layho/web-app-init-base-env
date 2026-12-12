"""One repair issue for one terminal exact-candidate failure. Does not merge or publish."""
import json
import re
from urllib.error import HTTPError, URLError
from urllib.request import Request, build_opener, ProxyHandler

import upgrade_pr as upgrade

MARKER = "upgrade-failure-head:"
LABEL = "preview-demand"
MAX_ATTEMPTS = 2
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


def _marker(row, head):
    text = (row.get("title") or "") + "\n" + (row.get("body") or "")
    return (MARKER + " " + head) in text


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


def _find(transport, repo, head):
    rows = _pages(transport, repo, "/issues?state=all&type=issues&limit=50&page=")
    if rows is None:
        return "incomplete", None
    matches = [row for row in rows if _marker(row, head) and _issue_state(row)]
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
