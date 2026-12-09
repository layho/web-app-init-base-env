"""Terminal exact-candidate failures produce one repair issue and then stop."""
from pathlib import Path
import json
import sys
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parents[1] / "deploy/app-init"
sys.path.insert(0, str(SOURCE))
import upgrade_failure as failure
sys.path.remove(str(SOURCE))

HEAD = "a" * 40
BASE = "b" * 40
TARGET = "c" * 40
APP = "layho/xz-ti-hunter"
LOG = (
    "FAILED tests/test_development_tasks.py::test_refresh_recovers_despite_fresh_snapshot[failed] "
    "- ModuleNotFoundError: No module named 'deploy.agent_service'\n"
    "FAILED tests/test_release_acceptance.py::test_accept_endpoint_persists_exact_sha_before_refresh "
    "- fastapi.exceptions.HTTPException: 409\n"
    "##[error]Process completed with exit code 41.\n"
)


def _status(head=HEAD, base=BASE, state="failure"):
    return {"id": 9, "context": "delivery-ci/exact-candidate", "status": state,
            "description": f"run=508 job=exact-candidate head={head} base={base} merge={'d'*40} tree={'e'*40}"}


class Transport:
    def __init__(self, log=LOG, issues=None, created=None):
        self.log = log
        self.issues = [] if issues is None else issues
        self.created = {"number": 44, "state": "open"} if created is None else created
        self.posts = 0

    def __call__(self, method, repo, path, payload=None):
        if path.endswith("/statuses?limit=50&page=1"):
            return [_status()]
        if path.endswith("/statuses?limit=50&page=2") or path.endswith("/statuses?limit=50&page=3"):
            return []
        if path == "/actions/runs/508/jobs":
            return {"jobs": [{"id": 1720, "name": "exact-candidate", "conclusion": "failure"},
                             {"id": 1719, "name": "prepare", "conclusion": "success"}]}
        if path == "/actions/jobs/1720/logs":
            return self.log
        if path.startswith("/issues?state=all"):
            return self.issues if path.endswith("page=1") else []
        if path.startswith("/labels?"):
            return [{"id": 7, "name": "preview-demand"}] if path.endswith("page=1") else []
        if method == "POST" and path == "/issues":
            self.posts += 1
            assert payload["labels"] == [7]
            assert "upgrade-failure-head: " + HEAD in payload["body"]
            assert "token" not in payload["body"].lower()
            self.issues.append({"number": self.created["number"], "state": "open",
                                "title": payload["title"], "body": payload["body"]})
            return self.created
        if path.startswith("/issues/"):
            number = int(path.rsplit("/", 1)[1])
            for row in self.issues:
                if row.get("number") == number:
                    return row
            return {"number": number, "state": "open", "body": "upgrade-failure-head: " + HEAD}
        raise AssertionError(path)


def test_application_schedule_matches_the_host_poll(monkeypatch):
    monkeypatch.delenv("APP_GITEA_POLL_SECONDS", raising=False)
    monkeypatch.delenv("APP_ISSUE_POLL_SECONDS", raising=False)
    from app.issue_poll import schedule
    from deploy.agent_service.polling import schedule as host_schedule

    assert schedule("gitea", "2026-12-10T00:00:00Z") == host_schedule("gitea", "2026-12-10T00:00:00Z")
    assert schedule("github", None) == host_schedule("github", None)
    assert schedule("gitlab", None) is None


def test_receipt_names_the_public_module_without_keeping_the_log():
    receipt = failure.failure_receipt(LOG)
    assert receipt["owner"] == "foundation"
    assert receipt["reason"] == "missing_public_module"
    assert receipt["exit_code"] == "41"
    assert receipt["modules"] == ["deploy.agent_service"]
    assert any(node.startswith("tests/test_release_acceptance.py::") for node in receipt["tests"])
    assert failure.failure_receipt(LOG + LOG) is None
    assert failure.failure_receipt("##[error]Process completed with exit code 99.\n") is None


def test_one_failure_creates_one_foundation_issue_and_then_links_it():
    transport = Transport()
    first = failure.reconcile(APP, 27, HEAD, BASE, TARGET, {}, transport=transport)
    assert first["state"] == "upgrade_repair_linked"
    assert first["repair_issue"] == 44
    assert first["repair_repository"] == "layho/web-app-init-base-env"
    assert first["repair_owner"] == "foundation"
    assert first["next_action"] == "wait_for_repair"
    assert transport.posts == 1
    second = failure.reconcile(APP, 27, HEAD, BASE, TARGET, first, transport=transport)
    assert second["repair_issue"] == 44
    assert transport.posts == 1


def test_closed_issue_for_the_same_head_is_not_recreated():
    transport = Transport(issues=[{"number": 44, "state": "closed", "pull_request": None,
                                   "body": "upgrade-failure-head: " + HEAD}])
    result = failure.reconcile(APP, 27, HEAD, BASE, TARGET, {}, transport=transport)
    assert result["state"] == "upgrade_review_required"
    assert result["reason"] == "repair_closed_unresolved"
    assert result["next_action"] == "review"
    assert transport.posts == 0


def test_long_log_keeps_the_trailing_receipt():
    class Stream:
        def __init__(self, payload):
            self.payload = payload
            self.offset = 0

        def read(self, size):
            block = self.payload[self.offset:self.offset + size]
            self.offset += len(block)
            return block

    prefix = b"x" * 400_000
    tail = (
        "FAILED tests/test_release_acceptance.py::test_accept_endpoint_persists_exact_sha_before_refresh\n"
        "##[error]Process completed with exit code 41.\n"
    ).encode()
    text = failure._read_tail(Stream(prefix + tail))
    receipt = failure.failure_receipt(text)
    assert receipt["owner"] == "foundation"
    assert receipt["exit_code"] == "41"
    assert "x" * 400_000 not in text
    try:
        failure._read_tail(Stream(b"y" * (8 * 1024 * 1024 + 1)))
    except ValueError as exc:
        assert str(exc) == "Upgrade failure log truncated"
    else:
        raise AssertionError("oversized log was accepted")


def test_unreadable_known_issue_is_not_replaced():
    previous = {"candidate_head": HEAD, "repair_issue": 44,
                "repair_repository": "layho/web-app-init-base-env",
                "repair_attempts": 0, "repair_owner": "foundation"}

    def boom(method, repo, path, payload=None):
        if path == "/issues/44":
            raise ValueError("hidden")
        raise AssertionError(path)

    first = failure.reconcile(APP, 27, HEAD, BASE, TARGET, previous, transport=boom)
    assert first["state"] == "error"
    assert first["repair_issue"] == 44
    assert first["repair_attempts"] == 1
    assert first["next_action"] == "retry"
    second = failure.reconcile(APP, 27, HEAD, BASE, TARGET, first, transport=boom)
    assert second["state"] == "upgrade_review_required"
    assert second["reason"] == "repair_read_failed"
    assert second["repair_issue"] == 44
    assert second["next_action"] == "review"


def test_short_status_page_still_finds_the_later_exact_row():
    class Later(Transport):
        def __call__(self, method, repo, path, payload=None):
            if path.endswith("/statuses?limit=50&page=1"):
                return [{"id": index, "context": "other", "status": "success"} for index in range(1, 31)]
            if path.endswith("/statuses?limit=50&page=2"):
                row = _status()
                row["id"] = 9000
                return [row]
            if "/statuses?limit=50&page=" in path:
                return []
            return super().__call__(method, repo, path, payload)

    transport = Later()
    result = failure.reconcile(APP, 27, HEAD, BASE, TARGET, {}, transport=transport)
    assert result["state"] == "upgrade_repair_linked"
    assert result["repair_issue"] == 44
    assert transport.posts == 1


def test_relink_keeps_the_receipt_reason_after_a_read_error():
    transport = Transport()
    linked = failure.reconcile(APP, 27, HEAD, BASE, TARGET, {}, transport=transport)
    assert linked["reason"] == "missing_public_module"
    assert linked["receipt_reason"] == "missing_public_module"

    def boom(method, repo, path, payload=None):
        if path == "/issues/44":
            raise ValueError("hidden")
        raise AssertionError(path)

    failed = failure.reconcile(APP, 27, HEAD, BASE, TARGET, linked, transport=boom)
    assert failed["reason"] == "repair_read_failed"
    assert failed["receipt_reason"] == "missing_public_module"
    assert failed["repair_issue"] == 44
    again = failure.reconcile(APP, 27, HEAD, BASE, TARGET, failed, transport=transport)
    assert again["reason"] == "missing_public_module"
    assert again["repair_issue"] == 44
    assert transport.posts == 1


def test_create_failure_keeps_the_receipt_on_the_stop():
    class Boom(Transport):
        def __call__(self, method, repo, path, payload=None):
            if method == "POST" and path == "/issues":
                raise ValueError("hidden")
            return super().__call__(method, repo, path, payload)

    transport = Boom()
    first = failure.reconcile(APP, 27, HEAD, BASE, TARGET, {}, transport=transport)
    assert first["state"] == "error"
    assert first["repair_attempts"] == 1
    assert first["failure_module"] == "deploy.agent_service"
    assert first["repair_exit"] == "41"
    assert first["receipt_reason"] == "missing_public_module"
    second = failure.reconcile(APP, 27, HEAD, BASE, TARGET, first, transport=transport)
    assert second["state"] == "upgrade_review_required"
    assert second["reason"] == "repair_create_failed"
    assert second["repair_attempts"] == 2
    assert second["failure_module"] == "deploy.agent_service"
    assert second["repair_exit"] == "41"
    assert second["receipt_reason"] == "missing_public_module"
    assert second["repair_owner"] == "foundation"
    assert "hidden" not in str(second)


def test_later_stop_keeps_a_stored_receipt():
    class Flip(Transport):
        def __init__(self):
            super().__init__()
            self.block_statuses = False

        def __call__(self, method, repo, path, payload=None):
            if method == "POST" and path == "/issues":
                raise ValueError("hidden")
            if self.block_statuses and "statuses?limit=50" in path:
                raise ValueError("hidden")
            return super().__call__(method, repo, path, payload)

    stored = {"candidate_head": HEAD, "repair_attempts": 0, "repair_owner": "foundation",
              "failure_module": "deploy.agent_service", "repair_exit": "41",
              "receipt_reason": "missing_public_module"}
    transport = Flip()
    transport.block_statuses = True
    retry = failure.reconcile(APP, 27, HEAD, BASE, TARGET, stored, transport=transport)
    assert retry["state"] == "error"
    assert retry["reason"] == "repair_read_failed"
    assert retry["repair_attempts"] == 1
    assert retry["repair_owner"] == "foundation"
    assert retry["failure_module"] == "deploy.agent_service"
    assert retry["repair_exit"] == "41"
    assert retry["receipt_reason"] == "missing_public_module"
    transport.block_statuses = False
    created = failure.reconcile(APP, 27, HEAD, BASE, TARGET, {}, transport=transport)
    assert created["repair_attempts"] == 1
    assert created["repair_owner"] == "foundation"
    transport.block_statuses = True
    stopped = failure.reconcile(APP, 27, HEAD, BASE, TARGET, created, transport=transport)
    assert stopped["state"] == "upgrade_review_required"
    assert stopped["reason"] == "repair_read_failed"
    assert stopped["repair_owner"] == "foundation"
    assert stopped["failure_module"] == "deploy.agent_service"
    assert stopped["repair_exit"] == "41"
    assert stopped["receipt_reason"] == "missing_public_module"
    limited = failure.reconcile(APP, 27, HEAD, BASE, TARGET, stopped, transport=transport)
    assert limited["reason"] == "repair_attempt_limit"
    assert limited["repair_owner"] == "foundation"
    assert limited["failure_module"] == "deploy.agent_service"
    assert limited["repair_exit"] == "41"
    assert limited["receipt_reason"] == "missing_public_module"


def test_read_failures_stop_after_two_attempts():
    def broken(*_args, **_kwargs):
        raise ValueError("hidden upstream")

    first = failure.reconcile(APP, 27, HEAD, BASE, TARGET, {}, transport=broken)
    assert first["state"] == "error"
    assert first["next_action"] == "retry"
    assert first["repair_attempts"] == 1
    assert "hidden" not in str(first)
    second = failure.reconcile(APP, 27, HEAD, BASE, TARGET, first, transport=broken)
    assert second["state"] == "upgrade_review_required"
    assert second["reason"] == "repair_read_failed"
    assert second["next_action"] == "review"
    third = failure.reconcile(APP, 27, HEAD, BASE, TARGET, second, transport=broken)
    assert third["reason"] == "repair_attempt_limit"
    assert third["next_action"] == "review"


def test_application_owned_failure_stays_on_the_application():
    owned = failure.failure_receipt(
        "E   AssertionError: app_modules/billing.py\n"
        "##[error]Process completed with exit code 41.\n")
    assert owned["owner"] == "application"
    assert owned["reason"] == "application_owned_failure"
    assert owned["tests"] == ["app_modules/billing.py"]
    mixed = failure.failure_receipt(
        "FAILED tests/test_billing.py::test_charge\n"
        "app_modules/billing.py:10: in charge\n"
        "##[error]Process completed with exit code 41.\n")
    assert mixed["owner"] == "application"
    assert mixed["tests"][0].startswith("tests/test_billing.py::")
    assert "app_modules/billing.py" in mixed["tests"]
    frontend = failure.failure_receipt(
        "src/app-modules/billing/Page.tsx(4,1): error TS2322\n"
        "##[error]Process completed with exit code 43.\n")
    assert frontend["owner"] == "application"
    assert frontend["phase"] == "frontend-failed"
    assert frontend["tests"] == ["src/app-modules/billing/Page.tsx"]
    absolute = failure.failure_receipt(
        "file:///work/frontend/src/app-modules/custom.test.mjs\n"
        "##[error]Process completed with exit code 43.\n")
    assert absolute["owner"] == "application"
    assert absolute["tests"] == ["frontend/src/app-modules/custom.test.mjs"]
    sql = failure.failure_receipt(
        "migrations/modules/notes/001.sql\n"
        "##[error]Process completed with exit code 42.\n")
    assert sql["owner"] == "application"
    not_owned = failure.failure_receipt(
        "app_modules/config.json\n"
        "##[error]Process completed with exit code 41.\n")
    assert not_owned["owner"] == "foundation"
    foundation = failure.failure_receipt(
        "FAILED tests/test_release_acceptance.py::test_accept_endpoint_persists_exact_sha_before_refresh\n"
        "##[error]Process completed with exit code 41.\n")
    assert foundation["owner"] == "foundation"
    assert foundation["reason"] == "managed_candidate_failure"
    transport = Transport(log=(
        "E   AssertionError: app_modules/billing.py\n"
        "##[error]Process completed with exit code 41.\n"))
    created = failure.reconcile(APP, 27, HEAD, BASE, TARGET, {}, transport=transport)
    assert created["repair_owner"] == "application"
    assert created["repair_repository"] == APP


class ConflictTransport:
    def __init__(self, issues=None):
        self.issues = [] if issues is None else issues
        self.posts = 0

    def __call__(self, method, repo, path, payload=None):
        if path.startswith("/issues?state=all"):
            return self.issues if path.endswith("page=1") else []
        if path.startswith("/labels?"):
            return [{"id": 7, "name": "preview-demand"}] if path.endswith("page=1") else []
        if method == "POST" and path == "/issues":
            self.posts += 1
            assert payload["labels"] == [7]
            assert "upgrade-conflict:" in payload["body"]
            assert "token" not in payload["body"].lower()
            row = {"number": 70, "state": "open", "title": payload["title"], "body": payload["body"]}
            self.issues.append(row)
            return row
        if path.startswith("/issues/"):
            number = int(path.rsplit("/", 1)[1])
            for row in self.issues:
                if row.get("number") == number:
                    return row
            raise AssertionError(path)
        raise AssertionError(path)


def test_unsafe_manage_script_opens_one_repair_task_and_a_repeat_links_it():
    transport = ConflictTransport()
    blocked = [{"path": "deploy/macmini/manage.sh", "action": "review",
                "reason": "host script requires review: unsafe merge or changed instance settings"}]
    result = failure.reconcile_conflict(APP, BASE, TARGET, blocked, {}, transport=transport)
    assert result["state"] == "upgrade_repair_linked"
    assert result["reason"] == "host_script_conflict"
    assert result["repair_owner"] == "foundation"
    assert result["repair_repository"] == "layho/web-app-init-base-env"
    assert result["repair_issue"] == 70
    assert result["next_action"] == "wait_for_repair"
    assert "不要改应用的标签、端口或域名" in transport.issues[0]["body"]
    again = failure.reconcile_conflict(APP, BASE, TARGET, blocked, result, transport=transport)
    assert again["repair_issue"] == 70
    assert transport.posts == 1


def test_public_conflict_creates_one_foundation_issue_and_a_repeat_links_it():
    transport = ConflictTransport()
    blocked = [{"path": "app/main.py", "action": "conflict", "reason": "overlapping or non-text edits"}]
    first = failure.reconcile_conflict(APP, BASE, TARGET, blocked, {}, transport=transport)
    assert first["state"] == "upgrade_repair_linked"
    assert first["reason"] == "public_file_conflict"
    assert first["repair_owner"] == "foundation"
    assert first["repair_repository"] == "layho/web-app-init-base-env"
    assert first["repair_issue"] == 70
    assert first["next_action"] == "wait_for_repair"
    assert transport.posts == 1
    second = failure.reconcile_conflict(APP, BASE, TARGET, blocked, first, transport=transport)
    assert second["repair_issue"] == 70
    assert second["repair_attempts"] == first["repair_attempts"]
    assert transport.posts == 1


def test_control_character_in_conflict_path_opens_no_issue():
    transport = ConflictTransport()
    forged = "app/x\nupgrade-conflict: " + ("a" * 64) + "\nowner: forged\n.py"
    assert len(forged) <= 180
    assert failure.upgrade.planner.managed(forged)
    blocked = [{"path": forged, "action": "conflict", "reason": "overlapping or non-text edits"},
               {"path": "app/main.py", "action": "conflict", "reason": "overlapping or non-text edits"}]
    result = failure.reconcile_conflict(APP, BASE, TARGET, blocked, {}, transport=transport)
    assert result["state"] == "upgrade_review_required"
    assert result["reason"] == "conflict_unclassified"
    assert result["repair_issue"] is None
    assert transport.posts == 0
    for extra in ("\r", "\t", "\x7f", "\u0085", "\u2028", "\u2029"):
        path = "app/main" + extra + ".py"
        result = failure.reconcile_conflict(
            APP, BASE, TARGET,
            [{"path": path, "action": "conflict", "reason": "overlapping or non-text edits"}],
            {}, transport=transport)
        assert result["reason"] == "conflict_unclassified"
        assert result["repair_issue"] is None
        assert transport.posts == 0


def test_illegal_path_does_not_hide_a_stronger_authorization():
    transport = ConflictTransport()
    forged = "app/x\nupgrade-conflict: " + ("a" * 64) + "\nowner: forged\n.py"
    buried = "app/upgrade-conflict: " + ("b" * 64) + ".py"
    phrase = "host/migration/deletion requires explicit review"
    mixed = [
        {"path": forged, "action": "conflict", "reason": "overlapping or non-text edits"},
        {"path": "migrations/001.sql", "action": "review", "reason": phrase},
        "not-a-row",
        {"path": buried, "action": "conflict", "reason": "overlapping or non-text edits"},
        {"path": "deploy/macmini/manage.sh", "action": "review", "reason": phrase, "deleted": True},
        {"path": "app/project_info.json", "action": "review", "reason": phrase},
        {"path": "app/main.py", "action": "conflict", "reason": "overlapping or non-text edits"},
    ]
    result = failure.reconcile_conflict(APP, BASE, TARGET, mixed, {}, transport=transport)
    assert result["state"] == "blocked"
    assert result["reason"] == "deletion_authorization_required"
    assert result["repair_owner"] == "operator"
    assert result["repair_issue"] is None
    assert result["next_action"] == "review"
    assert [item["path"] for item in result["file_reasons"]] == [
        "migrations/001.sql", "deploy/macmini/manage.sh", "app/project_info.json", "app/main.py"]
    assert transport.posts == 0
    assert "upgrade-conflict:" not in str(result)
    identity = failure.reconcile_conflict(APP, BASE, TARGET, [
        {"path": buried, "action": "conflict", "reason": "overlap"},
        {"path": "deploy/macmini/manage.sh", "action": "review",
         "reason": "host script requires review: unsafe merge or changed instance settings"},
    ], {}, transport=transport)
    assert identity["state"] == "upgrade_repair_linked"
    assert identity["reason"] == "host_script_conflict"
    assert identity["repair_issue"] == 70
    assert [item["path"] for item in identity["file_reasons"]] == ["deploy/macmini/manage.sh"]
    assert "upgrade-conflict:" not in json.dumps(
        {key: value for key, value in identity.items() if key != "candidate_head"})
    migration = failure.reconcile_conflict(APP, BASE, TARGET, [
        {"path": forged, "action": "conflict", "reason": "overlap"},
        {"path": "migrations/001.sql", "action": "review", "reason": phrase},
    ], {}, transport=transport)
    assert migration["reason"] == "host_change_authorization_required"
    assert [item["path"] for item in migration["file_reasons"]] == ["migrations/001.sql"]
    assert migration["repair_issue"] is None
    assert transport.posts == 1


def test_conflict_marker_must_be_its_own_line():
    fingerprint = "b" * 64
    buried = "app/upgrade-conflict: " + fingerprint + ".py"
    assert failure.upgrade.planner.managed(buried)
    transport = ConflictTransport(issues=[{
        "number": 71, "state": "open", "title": "unrelated", "pull_request": None,
        "body": "- " + buried + " class=public owner=foundation reason=public_file_conflict\n",
    }])
    blocked = [{"path": "app/main.py", "action": "conflict", "reason": "overlapping or non-text edits"}]
    created = failure.reconcile_conflict(APP, BASE, TARGET, blocked, {}, transport=transport)
    assert created["repair_issue"] == 70
    assert transport.posts == 1
    assert any(line == "upgrade-conflict: " + created["candidate_head"] for line in transport.issues[-1]["body"].split("\n"))
    again = failure.reconcile_conflict(APP, BASE, TARGET, blocked, created, transport=transport)
    assert again["repair_issue"] == 70
    assert transport.posts == 1
    marker_path = [{"path": buried, "action": "conflict", "reason": "overlapping or non-text edits"}]
    hidden = failure.reconcile_conflict(APP, BASE, TARGET, marker_path, {}, transport=transport)
    assert hidden["reason"] == "conflict_unclassified"
    assert hidden["repair_issue"] is None
    failure_marker = "app/upgrade-failure-head: " + ("c" * 40) + ".py"
    named = failure.reconcile_conflict(
        APP, BASE, TARGET,
        [{"path": failure_marker, "action": "conflict", "reason": "overlapping or non-text edits"}],
        {}, transport=transport)
    assert named["reason"] == "conflict_unclassified"
    assert transport.posts == 1


def test_closed_conflict_issue_is_not_recreated():
    fingerprint_body = None
    transport = ConflictTransport()
    blocked = [{"path": "app/main.py", "action": "conflict", "reason": "overlapping or non-text edits"}]
    created = failure.reconcile_conflict(APP, BASE, TARGET, blocked, {}, transport=transport)
    transport.issues[0]["state"] = "closed"
    stopped = failure.reconcile_conflict(APP, BASE, TARGET, blocked, created, transport=transport)
    assert stopped["state"] == "upgrade_review_required"
    assert stopped["reason"] == "repair_closed_unresolved"
    assert stopped["repair_issue"] == 70
    assert transport.posts == 1
    assert fingerprint_body is None


def _retired(body, fingerprint):
    lines = body.split("\n")
    return ("upgrade-conflict-resolved: " + fingerprint in lines
            and "upgrade-conflict: " + fingerprint not in lines)


def test_scheduler_resolved_conflict_opens_one_new_issue():
    transport = ConflictTransport()
    blocked = [{"path": "app/main.py", "action": "conflict", "reason": "overlapping or non-text edits"}]
    created = failure.reconcile_conflict(APP, BASE, TARGET, blocked, {}, transport=transport)
    fingerprint = created["candidate_head"]
    row = transport.issues[0]
    row["state"] = "closed"
    row["body"] = row["body"].replace(
        "upgrade-conflict: " + fingerprint, "upgrade-conflict-resolved: " + fingerprint, 1)
    fresh = failure.reconcile_conflict(APP, BASE, TARGET, blocked, {}, transport=transport)
    assert fresh["state"] == "upgrade_repair_linked"
    assert fresh["reason"] != "repair_closed_unresolved"
    assert transport.posts == 2
    again = failure.reconcile_conflict(APP, BASE, TARGET, blocked, created, transport=transport)
    assert again["state"] == "upgrade_repair_linked"
    assert again["reason"] != "repair_closed_unresolved"
    assert transport.posts == 2


def test_close_resolved_conflict_retires_the_marker():
    fingerprint = "ab" * 32
    store = {"number": 70, "state": "open", "pull_request": None,
             "body": "upgrade-conflict: " + fingerprint + "\nowner: foundation\n"}
    calls = {"patch": 0}

    def http(repo, path, method="GET", payload=None, text=False, app_repo=None):
        if method == "GET" and path == "/issues/70":
            return dict(store)
        if method == "PATCH" and path == "/issues/70":
            calls["patch"] += 1
            store["state"] = payload["state"]
            store["body"] = payload["body"]
            return dict(store)
        raise AssertionError((method, path))

    with patch.object(failure, "_http", side_effect=http):
        assert failure.close_resolved_conflict("layho/web-app-init-base-env", 70, fingerprint) is True
        assert failure.close_resolved_conflict("layho/web-app-init-base-env", 70, fingerprint) is True
        assert calls["patch"] == 1
        assert _retired(store["body"], fingerprint)
        assert failure.close_resolved_conflict("layho/web-app-init-base-env", 70, "c" * 64) is False
        store["pull_request"] = {"merged": False}
        assert failure.close_resolved_conflict("layho/web-app-init-base-env", 70, fingerprint) is False
    assert failure.close_resolved_conflict("not a repo", 70, fingerprint) is False


def test_application_verifier_conflict_is_opened_on_the_application():
    transport = ConflictTransport()
    blocked = [{"path": "app/verify.py", "action": "conflict", "reason": "overlapping add or local removal"}]
    result = failure.reconcile_conflict(APP, BASE, TARGET, blocked, {}, transport=transport)
    assert result["repair_owner"] == "application"
    assert result["repair_repository"] == APP
    assert result["reason"] == "application_verifier_conflict"
    assert "责任在应用仓库" in transport.issues[0]["body"]


def test_conflict_read_failures_stop_after_two_tries():
    def broken(method, repo, path, payload=None):
        raise ValueError("down")

    blocked = [{"path": "app/main.py", "action": "conflict", "reason": "overlapping or non-text edits"}]
    first = failure.reconcile_conflict(APP, BASE, TARGET, blocked, {}, transport=broken)
    assert first["state"] == "error"
    assert first["next_action"] == "retry"
    assert first["repair_attempts"] == 1
    second = failure.reconcile_conflict(APP, BASE, TARGET, blocked, first, transport=broken)
    assert second["state"] == "upgrade_review_required"
    assert second["reason"] == "repair_attempt_limit" or second["reason"] == "repair_read_failed"
    assert second["repair_attempts"] == 2
    third = failure.reconcile_conflict(APP, BASE, TARGET, blocked, second, transport=broken)
    assert third["reason"] == "repair_attempt_limit"
    assert third["repair_attempts"] == 2


def test_host_and_migration_review_is_not_a_deletion():
    transport = ConflictTransport()
    phrase = "host/migration/deletion requires explicit review"
    migration = failure.reconcile_conflict(APP, BASE, TARGET, [
        {"path": "migrations/001.sql", "action": "review", "reason": phrase}], {}, transport=transport)
    assert migration["reason"] == "host_change_authorization_required"
    assert migration["repair_issue"] is None
    removed = failure.reconcile_conflict(APP, BASE, TARGET, [
        {"path": "app/main.py", "action": "review", "reason": phrase, "deleted": True}], {}, transport=transport)
    assert removed["reason"] == "deletion_authorization_required"
    both = failure.reconcile_conflict(APP, BASE, TARGET, [
        {"path": "deploy/macmini/manage.sh", "action": "review",
         "reason": "host script requires review: unsafe merge or changed instance settings"},
        {"path": "migrations/001.sql", "action": "review", "reason": phrase}], {}, transport=transport)
    assert both["reason"] == "host_change_authorization_required"
    assert both["repair_issue"] is None
    assert [item["path"] for item in both["file_reasons"]] == [
        "deploy/macmini/manage.sh", "migrations/001.sql"]
    removed_script = failure.reconcile_conflict(APP, BASE, TARGET, [
        {"path": "deploy/macmini/manage.sh", "action": "review", "deleted": True,
         "reason": "host script requires review: unsafe merge or changed instance settings"}],
        {}, transport=transport)
    assert removed_script["reason"] == "deletion_authorization_required"
    assert transport.posts == 0


def test_many_ordinary_conflicts_open_one_issue_and_a_short_list_does_not():
    transport = ConflictTransport()
    many = [{"path": "app/f%d.py" % index, "action": "conflict",
             "reason": "overlapping or non-text edits"} for index in range(101)]
    created = failure.reconcile_conflict(APP, BASE, TARGET, many, {}, transport=transport)
    assert created["state"] == "upgrade_repair_linked"
    assert created["repair_issue"] == 70
    assert len(created["file_reasons"]) == 101
    assert "app/f100.py" in transport.issues[0]["body"]
    again = failure.reconcile_conflict(APP, BASE, TARGET, many, created, transport=transport)
    assert again["repair_issue"] == 70
    assert transport.posts == 1
    short = ConflictTransport()
    hidden = failure.reconcile_conflict(APP, BASE, TARGET, many, {}, transport=short, complete=False)
    assert hidden["reason"] == "conflict_list_truncated"
    assert hidden["repair_issue"] is None
    assert hidden["repair_owner"] == "operator"
    assert short.posts == 0
    phrase = "host/migration/deletion requires explicit review"
    seen = many[:-1] + [{"path": "migrations/001.sql", "action": "review", "reason": phrase}]
    host = failure.reconcile_conflict(APP, BASE, TARGET, seen, {}, transport=short, complete=False)
    assert host["reason"] == "host_change_authorization_required"
    assert host["repair_issue"] is None
    assert short.posts == 0


def test_failed_reread_keeps_the_linked_issue_for_two_tries():
    class Flaky(ConflictTransport):
        def __init__(self):
            super().__init__()
            self.gets = 0

        def __call__(self, method, repo, path, payload=None):
            if path.startswith("/issues/") and method == "GET":
                self.gets += 1
                raise ValueError("down")
            return super().__call__(method, repo, path, payload)

    transport = Flaky()
    blocked = [{"path": "app/main.py", "action": "conflict", "reason": "overlapping or non-text edits"}]
    created = failure.reconcile_conflict(APP, BASE, TARGET, blocked, {}, transport=transport)
    assert created["repair_issue"] == 70
    assert created["repair_attempts"] == 0
    assert transport.posts == 1
    first = failure.reconcile_conflict(APP, BASE, TARGET, blocked, created, transport=transport)
    assert first["state"] == "error"
    assert first["repair_issue"] == 70
    assert first["repair_attempts"] == 1
    second = failure.reconcile_conflict(APP, BASE, TARGET, blocked, first, transport=transport)
    assert second["state"] == "upgrade_review_required"
    assert second["reason"] == "repair_read_failed"
    assert second["repair_issue"] == 70
    assert second["repair_attempts"] == 2
    stopped = failure.reconcile_conflict(APP, BASE, TARGET, blocked, second, transport=transport)
    assert stopped["reason"] == "repair_attempt_limit"
    assert stopped["repair_issue"] == 70
    assert transport.gets == 2
    assert transport.posts == 1
