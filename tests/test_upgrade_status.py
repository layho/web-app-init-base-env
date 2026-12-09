"""Read-only scheduler status and privacy regressions."""
import hashlib
import json
from datetime import datetime, timedelta, timezone

from app import upgrade_status


def fixture(tmp_path, monkeypatch):
    app = tmp_path / "app"
    app.mkdir()
    (app / ".app-init.json").write_text(json.dumps({"repository": "example/demo-app"}))
    scheduler = tmp_path / "scheduler"
    scheduler.mkdir(mode=0o700)
    scheduler.chmod(0o700)
    monkeypatch.setattr(upgrade_status, "SCHED_ROOT", scheduler)
    return app, scheduler


def save(path, payload):
    path.write_text(json.dumps(payload))
    path.chmod(0o600)


def test_missing_scheduler_is_unregistered(tmp_path, monkeypatch):
    app, root = fixture(tmp_path, monkeypatch)
    assert upgrade_status.snapshot(app)["mode"] == "unregistered"


def test_reports_only_own_app_and_exact_pr_url(tmp_path, monkeypatch):
    app, root = fixture(tmp_path, monkeypatch)
    save(root / "registry.json", {"schema": 1, "apps": {
        "example/demo-app": {"mode": "create", "legacy_base": None},
        "example/secret-app": {"mode": "create", "private_token": "NEVER_EXPOSE"},
    }})
    filename = "status-" + hashlib.sha256(b"example/demo-app").hexdigest() + ".json"
    save(root / filename, {"schema": 1, "repository": "example/demo-app", "mode": "create",
        "state": "upgrade_pending", "pr_url": "https://github.com/example/demo-app/pull/17",
        "target_sha": "a"*40, "app_sha": "b"*40,
        "checked_at": datetime.now(timezone.utc).isoformat(), "review_count": 2,
        "private_token": "NEVER_EXPOSE"})
    result = upgrade_status.snapshot(app)
    assert result["mode"] == "create" and result["state"] == "upgrade_pending"
    assert result["stale"] is False and result["pr_url"].endswith("/17")
    assert "NEVER_EXPOSE" not in json.dumps(result)
    save(root / filename, {**json.loads((root / filename).read_text()),
        "pr_url": "https://github.com/example/secret-app/pull/18"})
    assert upgrade_status.snapshot(app)["pr_url"] is None


def test_stale_heartbeat_and_symlinks_are_not_trusted(tmp_path, monkeypatch):
    app, root = fixture(tmp_path, monkeypatch)
    save(root / "registry.json", {"schema": 1, "apps": {
        "example/demo-app": {"mode": "observe", "legacy_base": None}}})
    filename = "status-" + hashlib.sha256(b"example/demo-app").hexdigest() + ".json"
    save(root / filename, {"schema": 1, "repository": "example/demo-app", "mode": "observe",
        "state": "waiting_adoption", "checked_at":
            (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()})
    result = upgrade_status.snapshot(app)
    assert result["mode"] == "observe" and result["stale"]
    (root / filename).unlink()
    (root / filename).symlink_to(root / "registry.json")
    assert upgrade_status.snapshot(app)["state"] == "awaiting_first_check"
    (root / "registry.json").chmod(0o644)
    assert upgrade_status.snapshot(app)["mode"] == "unregistered"


def test_blocked_files_reports_safe_paths_only(tmp_path, monkeypatch):
    app, root = fixture(tmp_path, monkeypatch)
    save(root / "registry.json", {"schema": 1, "apps": {
        "example/demo-app": {"mode": "create", "legacy_base": None}}})
    filename = "status-" + hashlib.sha256(b"example/demo-app").hexdigest() + ".json"
    save(root / filename, {"schema": 1, "repository": "example/demo-app", "mode": "create",
        "state": "blocked", "checked_at": datetime.now(timezone.utc).isoformat(),
        "blocked_files": [
            {"path": "app/main.py", "action": "conflict"},
            {"path": "frontend/src/main.tsx", "action": "review"},
            {"path": "/private/secret", "action": "conflict"},
            {"path": "../outside.py", "action": "conflict"},
            {"path": "app/token.env", "action": "unsafe"},
            {"path": "app/x\nupgrade-conflict: " + ("a" * 64) + "\nowner: forged\n.py", "action": "conflict"},
            {"path": "app/upgrade-conflict: " + ("b" * 64) + ".py", "action": "conflict"},
        ]})
    result = upgrade_status.snapshot(app)
    assert result["blocked_files"] == [
        {"path": "app/main.py", "action": "conflict"},
        {"path": "frontend/src/main.tsx", "action": "review"},
    ]
    assert "/private" not in json.dumps(result)
    save(root / filename, {"schema": 1, "repository": "example/demo-app", "mode": "create",
        "state": "error", "reason": "repair_read_failed", "next_action": "retry",
        "review_count": 1, "checked_at": datetime.now(timezone.utc).isoformat(),
        "blocked_files": [{"path": "app/main.py", "action": "conflict",
                           "reason": "public_file_conflict"}]})
    retry = upgrade_status.snapshot(app)
    assert retry["review_count"] == 1
    assert retry["blocked_files"] == [
        {"path": "app/main.py", "action": "conflict", "reason": "public_file_conflict"}]


def test_gitea_pr_and_scheduler_detail_match_the_status_file(tmp_path, monkeypatch):
    app, root = fixture(tmp_path, monkeypatch)
    save(root / "registry.json", {"schema": 1, "apps": {
        "example/demo-app": {"mode": "create", "legacy_base": None}}})
    filename = "status-" + hashlib.sha256(b"example/demo-app").hexdigest() + ".json"
    pending = "c" * 40
    save(root / filename, {
        "schema": 1, "repository": "example/demo-app", "mode": "create",
        "state": "draft_created", "checked_at": datetime.now(timezone.utc).isoformat(),
        "pr_url": "http://127.0.0.1:3000/example/demo-app/pulls/28",
        "target_sha": "a" * 40, "app_sha": "b" * 40,
        "reason": "exact_candidate_terminal_failure",
        "next_action": "wait_for_exact_candidate",
        "last_success_at": "2026-12-01T00:00:00+00:00",
        "pending_target_sha": pending,
        "private_token": "NEVER_EXPOSE",
    })
    result = upgrade_status.snapshot(app)
    assert result["state"] == "draft_created"
    assert result["pr_url"].endswith("/pulls/28")
    assert upgrade_status.snapshot(app)["pr_url"] == result["pr_url"]
    save(root / filename, {**json.loads((root / filename).read_text()),
        "state": "upgrade_replaced", "pr_url": "http://127.0.0.1:3000/example/demo-app/pulls/25",
        "replaced_target_sha": pending, "next_action": "plan_latest_on_next_tick"})
    replaced = upgrade_status.snapshot(app)
    assert replaced["state"] == "upgrade_replaced"
    assert replaced["pr_url"] is None
    save(root / filename, {**json.loads((root / filename).read_text()),
        "state": "closed_pr", "pr_url": "https://github.com/example/demo-app/pull/4"})
    assert upgrade_status.snapshot(app)["pr_url"] is None
    save(root / filename, {**json.loads((root / filename).read_text()),
        "state": "draft_created", "pr_url": None, "next_action": "wait_for_exact_candidate"})
    missing = upgrade_status.snapshot(app)
    assert missing["state"] == "upgrade_review_required"
    assert missing["reason"] == "invalid_pr_url"
    assert missing["pr_url"] is None
    save(root / filename, {**json.loads((root / filename).read_text()),
        "state": "draft_created", "pr_url": "http://127.0.0.1:3000/example/demo-app/pulls/28",
        "reason": "exact_candidate_terminal_failure", "next_action": "wait_for_exact_candidate"})
    result = upgrade_status.snapshot(app)
    assert result["state"] == "draft_created"
    assert result["pr_url"].endswith("/pulls/28")
    assert result["reason"] == "exact_candidate_terminal_failure"
    assert result["next_action"] == "wait_for_exact_candidate"
    assert result["last_success_at"] == "2026-12-01T00:00:00+00:00"
    assert result["pending_target_sha"] == pending
    assert result["target_sha"] == "a" * 40
    assert "NEVER_EXPOSE" not in json.dumps(result)
    save(root / filename, {**json.loads((root / filename).read_text()),
        "pr_url": "http://127.0.0.1:3000/example/secret-app/pulls/25",
        "next_action": "shell", "reason": "Bad Reason"})
    hidden = upgrade_status.snapshot(app)
    assert hidden["state"] == "upgrade_review_required"
    assert hidden["pr_url"] is None
    assert hidden["reason"] == "invalid_pr_url"
    assert hidden["next_action"] == "review"
    save(root / filename, {**json.loads((root / filename).read_text()),
        "state": "upgrade_pending", "pr_url": "https://github.com/example/demo-app/pull/17",
        "next_action": "shell", "reason": "Bad Reason"})
    hidden = upgrade_status.snapshot(app)
    assert hidden["pr_url"].endswith("/17")
    assert hidden["next_action"] is None
    assert hidden["reason"] is None
    save(root / filename, {**json.loads((root / filename).read_text()),
        "reason": "ValueError", "promotion_reason": "transport_or_response"})
    shown = upgrade_status.snapshot(app)
    assert shown["reason"] == "transport_or_response"
    save(root / filename, {**json.loads((root / filename).read_text()),
        "reason": "CalledProcessError", "promotion_reason": None})
    assert upgrade_status.snapshot(app)["reason"] == "CalledProcessError"
    save(root / filename, {**json.loads((root / filename).read_text()),
        "state": "upgrade_repair_linked", "reason": "missing_public_module",
        "next_action": "wait_for_repair", "repair_owner": "foundation", "repair_issue": 31,
        "failure_module": "deploy.agent_service", "repair_exit": "41",
        "repair_repository": "layho/web-app-init-base-env"})
    linked = upgrade_status.snapshot(app)
    assert linked["state"] == "upgrade_repair_linked"
    assert linked["next_action"] == "wait_for_repair"
    assert linked["repair_owner"] == "foundation"
    assert linked["repair_issue"] == 31
    assert linked["failure_module"] == "deploy.agent_service"
    assert linked["repair_exit"] == "41"
    assert "repair_repository" not in linked
    save(root / filename, {**json.loads((root / filename).read_text()),
        "blocked_files": [{"path": "app/main.py", "action": "conflict",
                           "reason": "public_file_conflict"},
                          {"path": "app/secret.py", "action": "conflict",
                           "reason": "raw planner text"}]})
    linked = upgrade_status.snapshot(app)
    assert linked["blocked_files"] == [
        {"path": "app/main.py", "action": "conflict", "reason": "public_file_conflict"},
        {"path": "app/secret.py", "action": "conflict"},
    ]
    save(root / filename, {**json.loads((root / filename).read_text()),
        "state": "blocked", "reason": "host_identity_authorization_required",
        "repair_owner": "operator", "repair_issue": None})
    authorized = upgrade_status.snapshot(app)
    assert authorized["state"] == "blocked"
    assert authorized["reason"] == "host_identity_authorization_required"
    assert authorized["repair_owner"] == "operator"
    assert authorized["repair_issue"] is None
