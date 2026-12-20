"""Independent host scheduler for approved downstream repositories.

Creates draft upgrade PRs. Only explicitly approved Panel upgrades may be
promoted after exact MacCI success and independent safety verification. Never
deploys or touches installed application files, domains, databases or services.
"""
import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import sys
from tempfile import NamedTemporaryFile

import upgrade_pr as upgrade
import upgrade_auto_merge as auto_merge
import upgrade_auto_merge_gitea as gitea_merge
import upgrade_failure
import scheduler_lifecycle as lifecycle
import delivery_lane

ROOT = Path.home() / ".local/share/macmini-foundation-upgrades"
INTERVAL = 300
LABEL = "com.layho.foundation-upgrades"
MODES = {"observe", "create"}
# Blocked plans must be re-evaluated after runtime upgrades or changing
# merge rules, even if the GitHub SHAs remain unchanged. Never cache blocked.
TERMINAL = {"current", "closed_pr"}


def private_root():
    ROOT.mkdir(parents=True, mode=0o700, exist_ok=True)
    st = ROOT.lstat()
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise ValueError("Unsafe scheduler directory")


def read_json(path, default):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return default
    with os.fdopen(fd, "r", encoding="utf-8") as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077 or st.st_size > 2_000_000:
            raise ValueError("Unsafe scheduler state")
        return json.load(f)


def write_json(path, data):
    with NamedTemporaryFile(dir=ROOT, delete=False, mode="w", encoding="utf-8") as f:
        name = Path(f.name)
        try:
            os.fchmod(f.fileno(), 0o600)
            json.dump(data, f, ensure_ascii=False, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
            f.close()
            os.replace(name, path)
        finally:
            name.unlink(missing_ok=True)


@contextmanager
def lock(name):
    private_root()
    fd = os.open(ROOT / name, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(fd, "r+") as f:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
            raise ValueError("Unsafe scheduler lock")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def repository_valid(repo):
    return isinstance(repo, str) and upgrade.REPO.fullmatch(repo) and repo.lower() != upgrade.FOUNDATION.lower()


def registry():
    data = read_json(ROOT / "registry.json", {"schema": 1, "apps": {}})
    if data.get("schema") != 1 or not isinstance(data.get("apps"), dict) or len(data["apps"]) > 200:
        raise ValueError("Invalid scheduler registry")
    for repo, entry in data["apps"].items():
        if (not repository_valid(repo) or not isinstance(entry, dict)
                or entry.get("mode") not in MODES
                or (entry.get("legacy_base") is not None and not upgrade.SHA.fullmatch(entry["legacy_base"]))):
            raise ValueError("Invalid registered app")
    return data


def register(repo, mode, legacy_base=None, if_absent=False, authorize_merge=False):
    if not repository_valid(repo) or mode not in MODES:
        raise ValueError("Invalid app registration")
    if legacy_base is not None and not upgrade.SHA.fullmatch(legacy_base):
        raise ValueError("Invalid legacy base")
    with lock("registry.lock"):
        if lifecycle.has_repository(ROOT, repo):
            raise ValueError("Repository already has a generation-bound lifecycle registration")
        data = registry()
        # Serialize the legacy grant with lifecycle registration so an old
        # caller cannot create an unbound grant for a generation-managed app.
        if authorize_merge:
            upgrade.grant_auto_merge(repo)
        if if_absent and repo in data["apps"]:
            return
        data["apps"][repo] = {"mode": mode, "legacy_base": legacy_base}
        write_json(ROOT / "registry.json", data)


def status_path(repo):
    return ROOT / ("status-" + hashlib.sha256(repo.encode()).hexdigest() + ".json")


def open_upgrades(repo):
    return [p for p in upgrade.pull_rows(repo) if p.get("headRefName", "").startswith("base-upgrade/")]


def safe_url(repo, value):
    """Keep this app's GitHub or Gitea upgrade URL. Drop every other host."""
    if not isinstance(value, str) or len(value) > 300 or not upgrade.REPO.fullmatch(repo):
        return None
    if re.fullmatch(r"https://github\.com/" + re.escape(repo) + r"/pull/[1-9]\d*", value):
        return value
    roots = ["http://127.0.0.1:3000", "https://git.layho.com"]
    configured = upgrade.forge_web_root().strip().rstrip("/")
    if configured and configured not in roots:
        roots.append(configured)
    for root in roots:
        prefix = root.rstrip("/") + "/" + repo + "/pulls/"
        if value.startswith(prefix) and re.fullmatch(r"[1-9]\d*", value[len(prefix):]):
            return value
    return None


_SUCCESS = {"current", "upgrade_merged", "merged"}
_DROP_REPAIR = _SUCCESS | {"upgrade_replaced", "draft_created", "closed_pr", "waiting_adoption"}
_RESOLVE_CONFLICT = {"current", "upgrade_merged", "merged", "draft_created", "closed_pr"}
_HOLD_CONFLICT = {"waiting_adoption", "upgrade_replaced"}
_CLEAR_PR = {"upgrade_replaced", "closed_pr", "current", "waiting_adoption", "no_main"}
_OPEN_PR = {"draft_created", "upgrade_pending"}
_REPAIR_FIELDS = (
    "repair_owner", "repair_issue", "repair_repository", "candidate_head",
    "repair_attempts", "failure_module", "repair_exit", "receipt_reason",
)
_NEXT = {
    "current": "none", "closed_pr": "none", "waiting_adoption": "none",
    "upgrade_merged": "plan_latest_on_next_tick", "merged": "plan_latest_on_next_tick",
    "upgrade_replaced": "plan_latest_on_next_tick",
    "upgrade_admitted": "wait_for_exact_candidate",
    "upgrade_waiting_verification": "wait_for_exact_candidate",
    "upgrade_repair_linked": "wait_for_repair",
    "upgrade_pending": "wait_for_exact_candidate", "draft_created": "wait_for_exact_candidate",
    "upgrade_queued": "wait_for_delivery", "delivery_held": "retry",
    "error": "retry", "no_main": "retry",
    "upgrade_review_required": "review", "blocked": "review",
}
_ACTIONS = {"plan_latest_on_next_tick", "wait_for_exact_candidate", "wait_for_delivery",
            "wait_for_repair", "review", "retry", "none"}
_TIME = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9:\+\-\.Z]{8,32}\Z")


def _release_resolved_conflict(previous, state, extra):
    """Close the conflict issue when this plan no longer uses its fingerprint.

    Observe mode and a stale candidate replacement do not recompute the plan,
    so the issue stays open for the next plan. A failed close does not block
    the status write. A 40-hex failure repair is not closed here.
    """
    if not isinstance(previous, dict) or not isinstance(extra, dict):
        return
    head = previous.get("candidate_head")
    if not isinstance(head, str) or not re.fullmatch(r"[0-9a-f]{64}", head):
        return
    # An incomplete list must not retire a task the next complete plan can reuse.
    if extra.get("reason") == "conflict_list_truncated":
        return
    if "candidate_head" in extra:
        new_head = extra.get("candidate_head")
        # None or another conflict fingerprint means this plan replaced the task.
        # A 40-hex head belongs to an exact-candidate failure and does not.
        left = new_head is None or state == "upgrade_pending" or (
            isinstance(new_head, str) and re.fullmatch(r"[0-9a-f]{64}", new_head) and new_head != head)
    else:
        left = state in _RESOLVE_CONFLICT or state == "upgrade_pending"
    if not left:
        return
    number, repair_repo = previous.get("repair_issue"), previous.get("repair_repository")
    try:
        upgrade_failure.close_resolved_conflict(repair_repo, number, head)
    except (OSError, ValueError):
        return


def record(repo, mode, target, app_sha, state, **extra):
    """A waiting state keeps the previous success time."""
    try:
        previous = read_json(status_path(repo), {})
    except (OSError, ValueError):
        previous = {}
    if not isinstance(previous, dict):
        previous = {}
    _release_resolved_conflict(previous, state, extra)
    item = {"schema": 1, "repository": repo, "mode": mode, "target_sha": target,
            "app_sha": app_sha, "state": state,
            "checked_at": datetime.now(timezone.utc).isoformat()}
    # A 64-hex conflict fingerprint is not an exact-candidate failure. An open
    # upgrade PR means that blocked plan is gone, so do not carry its issue.
    previous_head = previous.get("candidate_head")
    if (state == "upgrade_pending" and isinstance(previous_head, str)
            and re.fullmatch(r"[0-9a-f]{64}", previous_head)
            and extra.get("candidate_head") != previous_head):
        extra = dict(extra)
        extra["candidate_head"] = None
        extra["repair_issue"] = None
        extra["repair_repository"] = None
        extra["repair_owner"] = None
        extra["repair_attempts"] = 0
    item.update(extra)
    # A same head keeps omitted repair fields. A different head does not.
    passed_head = extra.get("candidate_head")
    same_head = "candidate_head" not in extra or (
        isinstance(passed_head, str) and passed_head == previous.get("candidate_head"))
    if state not in _DROP_REPAIR and same_head:
        for key in _REPAIR_FIELDS:
            if key not in extra and key in previous:
                item[key] = previous[key]
    # The plan was not recomputed, so keep the conflict identity for the next plan.
    if state in _HOLD_CONFLICT:
        held = previous.get("candidate_head")
        if isinstance(held, str) and re.fullmatch(r"[0-9a-f]{64}", held):
            for key in ("repair_owner", "repair_issue", "repair_repository",
                        "candidate_head", "repair_attempts"):
                if key not in item and key in previous:
                    item[key] = previous[key]
    if item.get("reason") == "conflict_list_truncated":
        held = previous.get("candidate_head")
        if isinstance(held, str) and re.fullmatch(r"[0-9a-f]{64}", held):
            for key in ("repair_owner", "repair_issue", "repair_repository",
                        "candidate_head", "repair_attempts"):
                if key in previous:
                    item[key] = previous[key]
    passed_now = extra.get("candidate_head") if "candidate_head" in extra else None
    if (state != "upgrade_pending" and "candidate_head" in extra
            and isinstance(passed_now, str) and re.fullmatch(r"[0-9a-f]{40}", passed_now)
            and isinstance(previous.get("candidate_head"), str)
            and re.fullmatch(r"[0-9a-f]{64}", previous.get("candidate_head"))):
        # This tick did not recompute the conflict, so do not drop its issue.
        for key in ("repair_owner", "repair_issue", "repair_repository",
                    "candidate_head", "repair_attempts"):
            if key in previous:
                item[key] = previous[key]
    if not isinstance(item.get("reason"), str) or not item["reason"]:
        if state not in _SUCCESS | {"draft_created", "closed_pr", "waiting_adoption"}:
            item["reason"] = state
    if item.get("next_action") not in _ACTIONS:
        item["next_action"] = _NEXT.get(state, "review")
    # A created or pending upgrade must keep a real link. Closing an expired
    # candidate drops that link. An error keeps the previous real link so a
    # restart does not forget the open association.
    accepted = safe_url(repo, item.get("pr_url"))
    if state in _CLEAR_PR:
        item["pr_url"] = None
    elif state in _OPEN_PR and accepted is None:
        item["state"] = "upgrade_review_required"
        item["reason"] = "invalid_pr_url"
        item["next_action"] = "review"
        item["pr_url"] = None
    elif state == "error" and accepted is None:
        item["pr_url"] = safe_url(repo, previous.get("pr_url"))
    else:
        item["pr_url"] = accepted
    if state in _SUCCESS:
        item["last_success_at"] = item["checked_at"]
    else:
        previous_success = previous.get("last_success_at")
        if isinstance(previous_success, str) and _TIME.fullmatch(previous_success):
            item["last_success_at"] = previous_success
    _fit_blocked(item)
    write_json(status_path(repo), item)
    print(json.dumps(item, ensure_ascii=False), flush=True)
    return item


def approvals_path():
    return ROOT / "approved-review.json"


def approved_review(repo, target):
    """Operator-approved review paths for exactly this repository and target.

    Approvals are scoped to the target sha so a later release can never reuse
    an approval granted for different content."""
    try:
        data = json.loads(approvals_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ()
    entry = data.get("repositories", {}).get(repo) if isinstance(data, dict) else None
    paths = entry.get("targets", {}).get(target) if isinstance(entry, dict) else None
    return tuple(item for item in paths if isinstance(item, str)) if isinstance(paths, list) else ()


def approve(repo, target, path):
    """Record an explicit operator review for one host path and target."""
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
        raise ValueError("invalid repository")
    if not re.fullmatch(r"[0-9a-f]{40}", target):
        raise ValueError("invalid target sha")
    if not isinstance(path, str) or not path or ".." in path or path.startswith("/"):
        raise ValueError("invalid review path")
    private_root()
    with lock("registry.lock"):
        try:
            data = json.loads(approvals_path().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        data.setdefault("schema", 1)
        repositories = data.setdefault("repositories", {})
        entry = repositories.setdefault(repo, {"targets": {}})
        targets = entry.setdefault("targets", {})
        paths = set(targets.get(target, []))
        paths.add(path)
        targets[target] = sorted(paths)
    write_json(approvals_path(), data)
    return {"repository": repo, "target": target, "path": path}


def _remote_failure(exc):
    """Classify a git failure without retaining stderr or credentials."""
    if not isinstance(exc, subprocess.CalledProcessError):
        return None
    err = exc.stderr.decode("utf-8", "replace").lower() if isinstance(exc.stderr, (bytes, bytearray)) else ""
    if "authentication" in err or "permission denied" in err:
        return "credential_rejected", "review"
    if any(token in err for token in ("could not resolve", "connection refused", "connection timed out",
                                      "network is unreachable", "operation timed out")):
        return "network_unavailable", "retry"
    if exc.returncode == 128 and "not found" in err:
        return "repository_not_found", "review"
    return None


def _previous_status(repo):
    try:
        previous = read_json(status_path(repo), {})
    except (OSError, ValueError):
        return {}
    return previous if isinstance(previous, dict) else {}


def _repair_carry(repo, head):
    """A later write for the same head must keep the repair cap and the linked issue."""
    previous = _previous_status(repo)
    same = isinstance(head, str) and previous.get("candidate_head") == head
    if same or (head is None and isinstance(previous.get("candidate_head"), str)):
        return {key: previous[key] for key in _REPAIR_FIELDS if key in previous}
    if isinstance(head, str):
        return {"candidate_head": head, "repair_attempts": 0}
    return {}


def _current_failure(repo, mode, target, app_sha, url, pending_target, number):
    """A finished exact-candidate failure becomes one repair task, not a permanent wait."""
    head = gitea_merge.candidate_head(repo, number)
    decision = gitea_merge._status_decision(repo, head) if head else None
    if decision != "terminal":
        reason = "status_response_invalid" if decision is None else "exact_candidate_not_success"
        action = "review" if decision is None else "wait_for_exact_candidate"
        state = "upgrade_review_required" if action == "review" else "upgrade_waiting_verification"
        return record(repo, mode, target, app_sha, state, pr_url=url,
                      pending_target_sha=pending_target, reason=reason, next_action=action,
                      **_repair_carry(repo, head))
    stored = _previous_status(repo).get("candidate_head")
    if isinstance(stored, str) and re.fullmatch(r"[0-9a-f]{64}", stored):
        # The conflict repair is still the live task. Posting a failure issue
        # here would leave it untracked, because this tick cannot store its head.
        return record(repo, mode, target, app_sha, "upgrade_waiting_verification", pr_url=url,
                      pending_target_sha=pending_target, reason="exact_candidate_not_success",
                      next_action="wait_for_exact_candidate", **_repair_carry(repo, head))
    outcome = upgrade_failure.reconcile(repo, number, head, app_sha, pending_target, _previous_status(repo))
    state = outcome.pop("state")
    return record(repo, mode, target, app_sha, state, pr_url=url, pending_target_sha=pending_target, **outcome)


def _lifecycle_mutation(context, operation):
    if context is None:
        return True, operation()
    with lifecycle.mutation_guard(ROOT, context["identity"], context["registration_generation"]) as allowed:
        if not allowed:
            return False, None
        return True, operation()


def _lifecycle_fenced(repo, mode, target):
    previous = _previous_status(repo)
    return record(repo, mode, target, previous.get("app_sha"), "quiescing",
                  pr_url=safe_url(repo, previous.get("pr_url")),
                  reason="lifecycle_fence_active", next_action="none")



def _encoded_status(item):
    return len(json.dumps(item, ensure_ascii=False, sort_keys=True).encode("utf-8"))


def _fit_blocked(item):
    """Drop ordinary conflict paths until the status file fits the 32KiB reader.

    A stronger authorization path stays. The repair issue still lists every
    classified path; this only keeps the panel copy readable.
    """
    files = item.get("blocked_files")
    if not isinstance(files, list):
        return
    limit = 32768

    def fits(rows):
        probe = dict(item)
        probe["blocked_files"] = rows
        if isinstance(probe.get("review_count"), int):
            probe["review_count"] = len(rows)
        return _encoded_status(probe) <= limit

    if fits(files):
        return
    priority = upgrade_failure._AUTH_PRIORITY
    best = None
    best_rank = len(priority)
    for row in files:
        if not isinstance(row, dict):
            continue
        reason = row.get("reason")
        try:
            rank = priority.index(reason)
        except ValueError:
            continue
        if rank < best_rank:
            best = row
            best_rank = rank
    chosen = []
    for row in files:
        if row is best:
            continue
        trial = chosen + [row]
        if best is not None:
            trial.append(best)
        if fits(trial):
            chosen.append(row)
    if best is not None and fits(chosen + [best]):
        chosen.append(best)
    elif best is not None and fits([best]):
        chosen = [best]
    elif best is not None:
        chosen = []
    item["blocked_files"] = chosen
    if isinstance(item.get("review_count"), int):
        item["review_count"] = len(chosen)


def _prefer_auth(current, candidate):
    if candidate is None:
        return current
    priority = upgrade_failure._AUTH_PRIORITY
    if current not in priority:
        return candidate
    if priority.index(candidate) < priority.index(current):
        return candidate
    return current


def _oversized_reason(path, action, change):
    """A path past the 180-character display cap can still require authorization."""
    if action not in {"conflict", "review"} or not isinstance(path, str):
        return None
    deleted = isinstance(change, dict) and "new_sha256" in change and change.get("new_sha256") is None
    text = str(change.get("reason", "")) if isinstance(change, dict) else ""
    protected = path in upgrade.planner.PROTECTED
    if not (deleted or protected or action == "review"
            or path.startswith(("deploy/macmini/", "migrations/"))):
        return None
    if deleted:
        return "deletion_authorization_required"
    if path == "deploy/macmini/manage.sh" or "host script" in text:
        return "host_identity_authorization_required"
    if protected:
        return "app_config_authorization_required"
    if path.startswith(("deploy/macmini/", "migrations/")):
        return "host_change_authorization_required"
    return "manual_review_required"


def _cap_blocked(items):
    """Store at most 100 paths and keep the strongest authorization if it is later.

    The status reader rejects a file over 32KiB. A repair issue, when one is
    opened, still names every classified path.
    """
    if not isinstance(items, list) or len(items) <= 100:
        return items
    priority = upgrade_failure._AUTH_PRIORITY
    best = None
    best_rank = len(priority)
    for item in items:
        if not isinstance(item, dict):
            continue
        reason = item.get("reason")
        try:
            rank = priority.index(reason)
        except ValueError:
            continue
        if rank < best_rank:
            best = item
            best_rank = rank
            if rank == 0:
                break
    head = items[:100]
    if best is None or any(row is best for row in head):
        return head
    return items[:99] + [best]


def tick_app(repo, entry, target, force=False, *, lifecycle_context=None):
    """One application at a time. A different application uses another lock."""
    mode = entry["mode"] if isinstance(entry, dict) else None
    held = delivery_lane.try_lock(repo)
    if held is None:
        return record(repo, mode, target, None, "delivery_held",
                      reason="delivery_busy", next_action="retry")
    try:
        return _tick_app_locked(repo, entry, target, force, lifecycle_context=lifecycle_context)
    finally:
        held.release()


def _tick_app_locked(repo, entry, target, force=False, *, lifecycle_context=None):
    mode = entry["mode"]
    auto_merge.deny("not_checked")
    gitea_merge.deny("not_checked")
    try:
        app_sha = upgrade.remote_ref(upgrade.app_git_url(repo), "refs/heads/main")
        if not app_sha:
            return record(repo, mode, target, None, "no_main")
        if mode == "observe":
            return record(repo, mode, target, app_sha, "waiting_adoption")
        # Any outstanding upgrade, even for an older target, prevents stacking.
        pending = open_upgrades(repo)
        if pending:
            # Never silently select a random PR when several older upgrade
            # candidates are open; this needs a human/agent review.
            if len(pending) != 1:
                return record(repo, mode, target, app_sha, "upgrade_review_required",
                              reason="multiple_pending_upgrades", count=len(pending))
            row = pending[0]
            url = safe_url(repo, row.get("url"))
            branch = row.get("headRefName", "")
            match = re.fullmatch(r"base-upgrade/([0-9a-f]{40})", branch)
            if upgrade.is_gitea() and repo in gitea_merge.approved_repos():
                if not match or not isinstance(row.get("number"), int):
                    return record(repo, mode, target, app_sha, "upgrade_review_required",
                                  pr_url=url, reason="invalid_upgrade_branch", next_action="review")
                pending_target = match.group(1)
                official = gitea_merge.official_foundation_target(pending_target)
                if official:
                    allowed, promoted = _lifecycle_mutation(
                        lifecycle_context,
                        lambda: gitea_merge.promote(repo, row, app_sha, pending_target))
                    if not allowed:
                        return _lifecycle_fenced(repo, mode, target)
                    if promoted == "queued":
                        return record(repo, mode, target, app_sha, "upgrade_queued",
                                      pr_url=url, pending_target_sha=pending_target,
                                      reason="queued_for_delivery",
                                      next_action="wait_for_delivery")
                    if promoted == "retired":
                        return record(repo, mode, target, app_sha, "blocked",
                                      pr_url=url, pending_target_sha=pending_target,
                                      reason="protected_conflict_retired", next_action="none")
                    if promoted:
                        return record(repo, mode, target, app_sha, "upgrade_review_required",
                                      pr_url=url, pending_target_sha=pending_target,
                                      reason="unexpected_promote_result", next_action="review")
                    replaced = False
                    if (gitea_merge.last_reason == "exact_candidate_not_success"
                            and pending_target != target):
                        allowed, replaced = _lifecycle_mutation(
                            lifecycle_context,
                            lambda: gitea_merge.safe_replace(
                                repo, row, app_sha, target, "exact_candidate_terminal_failure"))
                        if not allowed:
                            return _lifecycle_fenced(repo, mode, target)
                    if replaced:
                        return record(repo, mode, target, app_sha, "upgrade_replaced",
                                      pr_url=url, replaced_target_sha=pending_target,
                                      reason="exact_candidate_terminal_failure",
                                      next_action="plan_latest_on_next_tick")
                    report_reasons = {"file_scope_mismatch", "upgrade_report_mismatch",
                                      "upgrade_report_invalid", "upgrade_change_invalid"}
                    replaced = False
                    if gitea_merge.last_reason in report_reasons and pending_target != target:
                        allowed, replaced = _lifecycle_mutation(
                            lifecycle_context,
                            lambda: gitea_merge.safe_replace(
                                repo, row, app_sha, target, "invalid_upgrade_report"))
                        if not allowed:
                            return _lifecycle_fenced(repo, mode, target)
                    if replaced:
                        return record(repo, mode, target, app_sha, "upgrade_replaced",
                                      pr_url=url, replaced_target_sha=pending_target,
                                      replacement_reason="invalid_upgrade_report",
                                      reason="invalid_upgrade_report",
                                      next_action="plan_latest_on_next_tick")
                    waiting = gitea_merge.last_reason or "not_checked"
                    if waiting in {"human_commit_present", "not_replacable_draft",
                                   "file_scope_not_auto", "tested_or_in_flight",
                                   "merge_not_ready"}:
                        return record(repo, mode, target, app_sha, "upgrade_review_required",
                                      pr_url=url, pending_target_sha=pending_target,
                                      reason=waiting, next_action="review")
                    if waiting == "exact_candidate_not_success" and pending_target == target:
                        allowed, failure = _lifecycle_mutation(
                            lifecycle_context,
                            lambda: _current_failure(repo, mode, target, app_sha, url,
                                                     pending_target, row.get("number")))
                        if not allowed:
                            return _lifecycle_fenced(repo, mode, target)
                        return failure
                    return record(repo, mode, target, app_sha, "upgrade_review_required",
                                  pr_url=url, pending_target_sha=pending_target,
                                  reason=waiting, next_action="review")
                replaced = False
                if pending_target != target:
                    allowed, replaced = _lifecycle_mutation(
                        lifecycle_context,
                        lambda: gitea_merge.safe_replace(
                            repo, row, app_sha, target, "unknown_or_nonancestor_target"))
                    if not allowed:
                        return _lifecycle_fenced(repo, mode, target)
                if replaced:
                    return record(repo, mode, target, app_sha, "upgrade_replaced",
                                  pr_url=url, replaced_target_sha=pending_target,
                                  reason="stale_untested_or_failed_candidate",
                                  next_action="plan_latest_on_next_tick")
                kept = gitea_merge.last_reason if gitea_merge.last_reason not in {None, "", "not_checked"} else "unknown_or_nonancestor_target"
                return record(repo, mode, target, app_sha, "upgrade_review_required",
                              pr_url=url, pending_target_sha=pending_target,
                              reason=kept, next_action="review")
            if repo not in auto_merge.approved_repos():
                return record(repo, mode, target, app_sha, "upgrade_pending", pr_url=url,
                              reason="not_auto_merge_approved", next_action="review")
            if not match or not isinstance(row.get("number"), int):
                return record(repo, mode, target, app_sha, "upgrade_review_required",
                              pr_url=url, reason="invalid_upgrade_branch")
            pending_target = match.group(1)
            if not auto_merge.official_foundation_target(pending_target):
                # A stale, never-tested scheduler Draft for an older target is
                # safely replaced so it cannot block the latest version. Any
                # human commit, in-flight test or Ready transition keeps it.
                replaced = False
                if pending_target != target:
                    allowed, replaced = _lifecycle_mutation(
                        lifecycle_context,
                        lambda: auto_merge.safe_replace(
                            repo, row, app_sha, target, "unknown_or_nonancestor_target"))
                    if not allowed:
                        return _lifecycle_fenced(repo, mode, target)
                if replaced:
                    # The latest target is planned on the next scheduled tick,
                    # mirroring the promote-merge path.
                    return record(repo, mode, target, app_sha, "upgrade_replaced",
                                  pr_url=url, replaced_target_sha=pending_target)
                return record(repo, mode, target, app_sha, "upgrade_review_required",
                              pr_url=url, reason="unknown_or_nonancestor_target")
            else:
                # Old source target must not block further versions: safely merge
                # the exact previously tested candidate and re-check new main on
                # the next scheduled tick before planning the latest version.
                allowed, promoted = _lifecycle_mutation(
                    lifecycle_context,
                    lambda: auto_merge.promote(repo, row, app_sha, pending_target))
                if not allowed:
                    return _lifecycle_fenced(repo, mode, target)
                if promoted == "queued":
                    return record(repo, mode, target, app_sha, "upgrade_queued",
                                  pr_url=url, pending_target_sha=pending_target,
                                  reason="queued_for_delivery", next_action="wait_for_delivery")
                if promoted == "published":
                    return record(repo, mode, target, app_sha, "upgrade_merged",
                                  pr_url=url, pending_target_sha=pending_target,
                                  reason="delivery_published", merged_now=True,
                                  next_action="plan_latest_on_next_tick")
                if promoted:
                    return record(repo, mode, target, app_sha, "upgrade_review_required",
                                  pr_url=url, pending_target_sha=pending_target,
                                  reason="unexpected_promote_result", next_action="review")
                if auto_merge.last_reason == "macci_not_success_or_untrusted":
                    # Controlled test admission (W05): the fully validated
                    # scheduler Draft is marked Ready so the normal MacCI lane
                    # tests it; merging still requires the trusted exact receipt.
                    allowed, admitted = _lifecycle_mutation(
                        lifecycle_context,
                        lambda: auto_merge.admit(repo, row, app_sha, pending_target))
                    if not allowed:
                        return _lifecycle_fenced(repo, mode, target)
                    if admitted:
                        return record(repo, mode, target, app_sha, "upgrade_admitted",
                                      pr_url=url, pending_target_sha=pending_target,
                                      reason="waiting_formal_test")
                replace_reasons = {"file_scope_mismatch", "upgrade_report_mismatch",
                                   "upgrade_report_invalid", "upgrade_change_invalid"}
                replaced = False
                if auto_merge.last_reason in replace_reasons and pending_target != target:
                    allowed, replaced = _lifecycle_mutation(
                        lifecycle_context,
                        lambda: auto_merge.safe_replace(repo, row, app_sha, target,
                                                        "invalid_upgrade_report"))
                    if not allowed:
                        return _lifecycle_fenced(repo, mode, target)
                if replaced:
                    # A stale scheduler Draft whose recorded report no longer
                    # matches its own diff can never be promoted; close it the
                    # same way an unknown-target Draft is closed and re-plan the
                    # latest target on the next tick. Any test, human commit or
                    # Ready transition keeps the PR (checked inside).
                    return record(repo, mode, target, app_sha, "upgrade_replaced",
                                  pr_url=url, replaced_target_sha=pending_target,
                                  replacement_reason="invalid_upgrade_report")
                return record(repo, mode, target, app_sha, "upgrade_waiting_verification",
                              pr_url=url, pending_target_sha=pending_target, reason=auto_merge.last_reason)
        previous = read_json(status_path(repo), {})
        if (not force and previous.get("state") == "blocked"
                and previous.get("reason") == "protected_conflict_retired"
                and previous.get("app_sha") == app_sha
                and previous.get("pending_target_sha") == target
                and previous.get("mode") == mode):
            # This exact baseline and target already produced an unmergeable
            # protected-file draft. A later official target still plans normally.
            return record(repo, mode, target, app_sha, "blocked",
                          pr_url=previous.get("pr_url"),
                          pending_target_sha=previous.get("pending_target_sha"),
                          reason="protected_conflict_retired", next_action="none")
        if (not force and previous.get("state") in TERMINAL and previous.get("app_sha") == app_sha
                and previous.get("target_sha") == target and previous.get("mode") == mode
                and previous.get("legacy_base") == entry.get("legacy_base")):
            extra = {k: previous[k] for k in ("pr_url", "review_count", "legacy_base") if k in previous}
            return record(repo, mode, target, app_sha, previous["state"], **extra)
        allowed, result = _lifecycle_mutation(
            lifecycle_context,
            lambda: upgrade.coordinate(repo, entry.get("legacy_base"), True, expected_target=target,
                                       expected_app=app_sha,
                                       approved_review=approved_review(repo, target)))
        if not allowed:
            return _lifecycle_fenced(repo, mode, target)
        state = result["state"]
        if state == "existing_pr":
            pr = result["pr"]
            state = "upgrade_pending" if pr.get("state") == "OPEN" else "closed_pr"
            url = safe_url(repo, pr.get("url"))
        else:
            url = safe_url(repo, result.get("url"))
        if state not in {"current", "blocked", "draft_created", "upgrade_pending", "closed_pr"}:
            raise ValueError("Unexpected coordinator result")
        flagged = []
        truncated = False
        oversized = None
        for change in result.get("changes", []):
            if not isinstance(change, dict) or change.get("action") not in {"review", "conflict"}:
                continue
            path, action = change.get("path"), change["action"]
            # The planner only reports tracked code paths. Do not expose
            # file content, token paths or arbitrary untrusted text.
            if not (isinstance(path, str) and upgrade.planner.managed(path)):
                continue
            if len(path) > 180:
                # The panel cannot show it. Leaving it out would make the
                # remaining files look like a complete ordinary conflict.
                truncated = True
                oversized = _prefer_auth(oversized, _oversized_reason(path, action, change))
                continue
            if len(flagged) >= 500:
                # The remaining changes were not classified. reconcile_conflict
                # must not open an issue from this prefix.
                truncated = True
                break
            # The shared planner phrase also says "deletion"; only a missing
            # target blob is one.
            item = {"path": path, "action": action,
                    "reason": str(change.get("reason", ""))[:120]}
            if "new_sha256" in change and change.get("new_sha256") is None:
                item["deleted"] = True
            flagged.append(item)
        detail = result.get("reason")
        if not (isinstance(detail, str) and re.fullmatch(r"[a-z0-9_]{1,80}", detail)):
            detail = None
        fields = {"reason": detail} if detail else {}
        # An ordinary conflict, including a manage.sh edit the safe merge
        # refuses, gets one repair task. A migration, deletion, or
        # application-config change stays blocked and names the authorization.
        # A list that stopped at 500 is incomplete: do not open an issue, but
        # still surface an authorization path that was already classified.
        if state == "blocked" and oversized is not None:
            # Classify the displayable files for a stronger reason, but do not
            # open an issue: the oversized path was not part of that list.
            codes = [oversized]
            shown_items = []
            for item in flagged:
                classified = upgrade_failure.classify_blocked(
                    item.get("path"), item.get("action"), item.get("reason"),
                    deleted=item.get("deleted") is True)
                if classified is None:
                    codes.append("manual_review_required")
                    continue
                if classified["disposition"] == "authorize":
                    codes.append(classified["reason"])
                shown_items.append(classified)
            reason = oversized
            for code in codes:
                reason = _prefer_auth(reason, code)
            fields = {"reason": reason, "next_action": "review", "repair_owner": "operator",
                      "repair_issue": None, "repair_repository": None,
                      "candidate_head": None, "repair_attempts": 0}
            flagged = _cap_blocked(upgrade_failure._file_reasons(shown_items))
        elif state == "blocked" and flagged:
            outcome = upgrade_failure.reconcile_conflict(
                repo, app_sha, target, flagged, _previous_status(repo),
                complete=not truncated)
            state = outcome.pop("state")
            revised = outcome.pop("file_reasons", None)
            if isinstance(revised, list):
                flagged = _cap_blocked(revised)
            else:
                # Classification rejected the list. Do not keep the raw paths.
                flagged = []
            fields = outcome
        elif state == "blocked" and truncated:
            fields = {"reason": "conflict_list_truncated", "next_action": "review",
                      "repair_owner": "operator", "repair_issue": None,
                      "repair_repository": None, "candidate_head": None,
                      "repair_attempts": 0}
        shown = flagged if state in {"blocked", "upgrade_repair_linked", "upgrade_review_required", "error"} else []
        return record(repo, mode, target, app_sha, state, pr_url=url, review_count=len(shown),
                      blocked_files=shown,
                      legacy_base=entry.get("legacy_base"),
                      **fields)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        # Never log raw subprocess stderr or credentials. A missing repository
        # is not retried forever and does not stop the other applications.
        carried = _repair_carry(repo, None)
        classified = _remote_failure(exc)
        if classified is not None:
            reason, action = classified
            return record(repo, mode, target, locals().get("app_sha"), "error",
                          reason=reason, next_action=action,
                          pr_url=safe_url(repo, locals().get("url")), **carried)
        detail = None
        for module in (gitea_merge, auto_merge):
            candidate = getattr(module, "last_reason", None)
            if isinstance(candidate, str) and re.fullmatch(r"[a-z0-9_]{1,80}", candidate) and candidate != "not_checked":
                detail = candidate
                break
        return record(repo, mode, target, locals().get("app_sha"), "error",
                      reason=type(exc).__name__, promotion_reason=detail, next_action="retry",
                      pr_url=safe_url(repo, locals().get("url")), **carried)


_AUTOMATION = Path("/private/var/db/base-agent-app-automation")
_PROJECT = re.compile(r"[a-z0-9][a-z0-9-]{0,39}\Z")


def _write_private(path, content, mode):
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        temp = Path(tmp.name)
        try:
            os.fchmod(tmp.fileno(), mode)
            tmp.write(content)
            tmp.flush()
            os.fsync(tmp.fileno())
            tmp.close()
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)
    os.chmod(path, mode)


def _stop_coordinator(script):
    """Restart only the coordinator whose argv is this installed file."""
    completed = subprocess.run(
        ["/bin/ps", "-axww", "-o", "pid=,uid=,command="],
        text=True, capture_output=True, timeout=5, check=False)
    if completed.returncode:
        return
    marker = str(script)
    for line in completed.stdout.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) != 3 or not parts[0].isdigit() or parts[1] != str(os.getuid()):
            continue
        if marker not in parts[2].split():
            continue
        pid = int(parts[0])
        if pid <= 1 or pid == os.getpid():
            continue
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            continue


def refresh_coordinators(runtime=None, automation=None):
    """Copy the reviewed coordinator onto applications installed earlier.

    Existing apps keep their LaunchDaemon, token, and checkout. A re-init is
    not required. Tests pass explicit directories; a pytest run of tick() does
    not touch the installed copies.
    """
    explicit = runtime is not None or automation is not None
    if not explicit and os.environ.get("PYTEST_CURRENT_TEST"):
        return
    runtime = Path(runtime) if runtime is not None else ROOT / "runtime"
    automation = Path(automation) if automation is not None else _AUTOMATION
    source = runtime / "app_coordinator.py"
    lane = runtime / "delivery_lane.py"
    if (not source.is_file() or source.is_symlink() or not lane.is_file() or lane.is_symlink()
            or not automation.is_dir() or automation.is_symlink()):
        return
    desired = source.read_bytes()
    lane_bytes = lane.read_bytes()
    for child in automation.iterdir():
        if not child.is_dir() or child.is_symlink() or not _PROJECT.fullmatch(child.name):
            continue
        target = child / "coordinator.py"
        lane_target = child / "delivery_lane.py"
        try:
            info = target.lstat()
        except OSError:
            continue
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077
                or target.is_symlink()):
            continue
        if lane_target.exists() and (lane_target.is_symlink() or not lane_target.is_file()):
            continue
        try:
            changed = target.read_bytes() != desired or not lane_target.is_file() or lane_target.read_bytes() != lane_bytes
        except OSError:
            continue
        if not changed:
            continue
        try:
            _write_private(lane_target, lane_bytes, 0o600)
            _write_private(target, desired, 0o700)
        except OSError:
            continue
        _stop_coordinator(target)


_STAGE = {"name": "start"}


def stage(name):
    _STAGE["name"] = name


def tick(force=False):
    # Explicitly opted-in installations may refresh the independently copied
    # host runtime only from accepted official main. This runs BEFORE the
    # scheduler's tick lock because the trusted installer acquires that lock.
    # Its subprocess cannot circumvent the application PR safety gates.
    updater = ROOT / "runtime" / "upgrade_runtime_auto.py"
    stage("runtime_update")
    if updater.is_file() and not updater.is_symlink():
        try:
            update_result = subprocess.run([sys.executable, "-B", str(updater)],
                           check=False, timeout=360,
                           stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL)
            print(json.dumps({"event":"runtime_update","exit_code":update_result.returncode,
                "checked_at":datetime.now(timezone.utc).isoformat()}),flush=True)
        except (OSError, subprocess.TimeoutExpired) as exc:
            print(json.dumps({"event":"runtime_update","reason":type(exc).__name__,
                "checked_at":datetime.now(timezone.utc).isoformat()}),flush=True)
    stage("coordinator_refresh")
    try:
        refresh_coordinators()
    except (OSError, ValueError):
        print(json.dumps({"event":"coordinator_refresh","reason":"unavailable",
            "checked_at":datetime.now(timezone.utc).isoformat()}),flush=True)
    # LaunchAgent must never ask for credentials or access an interactive terminal.
    os.environ["GIT_TERMINAL_PROMPT"] = "0"
    os.environ["GIT_SSH_COMMAND"] = "ssh -o BatchMode=yes"
    os.environ["GH_PROMPT_DISABLED"] = "1"
    with lock("tick.lock"):
        stage("registry")
        with lock("registry.lock"):
            apps = registry()["apps"]
        stage("remote_ref")
        target = upgrade.remote_ref(upgrade.SOURCE_URL, "refs/heads/main")
        if not target:
            raise ValueError("Official foundation main unavailable")
        stage("apps")
        for repo, entry in sorted(apps.items()):
            stage("app:" + repo)
            tick_app(repo, entry, target, force)
        stage("lifecycle_registry")
        entries = lifecycle.active_registrations(ROOT, exclude_repositories=apps)
        for item in entries:
            identity = item["identity"]
            repo = identity["repository"]
            stage("lifecycle_app:" + identity["app_id"][:12])
            tick_app(repo, {"mode": item["mode"]}, target, force,
                     lifecycle_context={"identity": identity,
                                        "registration_generation": item["registration_generation"]})
        stage("done")


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    r = sub.add_parser("register")
    r.add_argument("--repo", required=True)
    r.add_argument("--mode", choices=sorted(MODES), default="observe")
    r.add_argument("--legacy-base")
    r.add_argument("--if-absent", action="store_true", help="Preserve an existing registration")
    r.add_argument("--authorize-merge", action="store_true",
                   help="Persist auto-merge authorization for this newly initialized app")
    t = sub.add_parser("tick")
    t.add_argument("--force", action="store_true")
    sub.add_parser("list")
    ap = sub.add_parser("approve")
    ap.add_argument("--repo", required=True)
    ap.add_argument("--target", required=True)
    ap.add_argument("--path", action="append", required=True)
    lifecycle_parser = sub.add_parser("lifecycle")
    lifecycle_sub = lifecycle_parser.add_subparsers(dest="lifecycle_action", required=True)
    for name in ("register", "status", "quiesce", "drain", "unregister", "restore"):
        command = lifecycle_sub.add_parser(name)
        command.add_argument("--app-id", required=True)
        command.add_argument("--provider", required=True)
        command.add_argument("--forge-instance", required=True)
        command.add_argument("--repo", required=True)
        command.add_argument("--environment", required=True, choices=["main"])
        if name == "register":
            command.add_argument("--registration-request-id", required=True)
            command.add_argument("--mode", choices=sorted(MODES), default="create")
        elif name == "status":
            query = command.add_mutually_exclusive_group(required=True)
            query.add_argument("--registration-generation", type=int)
            query.add_argument("--registration-request-id")
            command.add_argument("--operation-id")
        else:
            command.add_argument("--registration-generation", type=int, required=True)
            command.add_argument("--operation-id", required=True)
    args = parser.parse_args()
    try:
        if args.command == "lifecycle":
            if args.lifecycle_action == "register":
                identity = lifecycle.make_identity(args.provider, args.forge_instance,
                                                   args.repo, args.environment, args.app_id)
                with lock("registry.lock"):
                    legacy_repositories = registry()["apps"]
                    protected_repositories = (set(legacy_repositories)
                                              | set(auto_merge.APPROVED_REPOS)
                                              | set(gitea_merge.APPROVED_REPOS)
                                              | set(upgrade.persisted_auto_merge_repos(
                                                  identity["provider"], identity["forge_instance"], include_lifecycle=False)))
                    result = lifecycle.register(ROOT, identity, args.registration_request_id, args.mode,
                                                legacy_repositories=protected_repositories)
            else:
                identity = lifecycle.identity_from_document({
                    "app_id": args.app_id, "provider": args.provider,
                    "forge_instance": args.forge_instance, "repository": args.repo.lower(),
                    "environment": args.environment})
            if args.lifecycle_action == "status":
                result = lifecycle.status(ROOT, identity,
                                          generation=args.registration_generation,
                                          request_id=args.registration_request_id)
                if args.operation_id is not None and result["operation_id"] != args.operation_id:
                    raise lifecycle.LifecycleError("operation_mismatch")
            elif args.lifecycle_action != "register":
                action = getattr(lifecycle, args.lifecycle_action)
                result = action(ROOT, identity, args.registration_generation, args.operation_id)
            print(json.dumps(result, ensure_ascii=False, sort_keys=True), flush=True)
            return 0
        if args.command == "register":
            # The grant and legacy registry update are serialized against the
            # generation-bound registration path by registry.lock.
            register(args.repo, args.mode, args.legacy_base, if_absent=args.if_absent,
                     authorize_merge=args.authorize_merge)
        elif args.command == "tick":
            tick(args.force)
        elif args.command == "approve":
            for path in args.path:
                print(json.dumps(approve(args.repo, args.target, path), ensure_ascii=False))
        else:
            private_root()
            print(json.dumps(registry(), ensure_ascii=False, indent=2))
    except lifecycle.LifecycleError as exc:
        if args.command == "lifecycle":
            error = {"schema": 1, "identity": locals().get("identity"),
                     "registration_generation": getattr(args, "registration_generation", None),
                     "operation_id": getattr(args, "operation_id", None), "state": "error",
                     "scheduler": {"actions_in_flight": None, "pending_upgrade_candidates": None},
                     "authorization": {"auto_merge": "unknown"}, "code": exc.code}
            print(json.dumps(error, ensure_ascii=False, sort_keys=True), file=sys.stdout, flush=True)
            return exc.status
        print("Scheduler lifecycle error: " + exc.code, file=sys.stderr, flush=True)
        return exc.status
    except BlockingIOError:
        if args.command == "lifecycle":
            error = {"schema": 1, "identity": locals().get("identity"),
                     "registration_generation": getattr(args, "registration_generation", None),
                     "operation_id": getattr(args, "operation_id", None), "state": "error",
                     "scheduler": {"actions_in_flight": None, "pending_upgrade_candidates": None},
                     "authorization": {"auto_merge": "unknown"}, "code": "registry_busy"}
            print(json.dumps(error, ensure_ascii=False, sort_keys=True), file=sys.stdout, flush=True)
            return 3
        print("Scheduler busy; next scheduled invocation will retry", flush=True)
        return 0 if args.command == "tick" else 1
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        if args.command == "lifecycle":
            error = {"schema": 1, "identity": locals().get("identity"),
                     "registration_generation": getattr(args, "registration_generation", None),
                     "operation_id": getattr(args, "operation_id", None), "state": "error",
                     "scheduler": {"actions_in_flight": None, "pending_upgrade_candidates": None},
                     "authorization": {"auto_merge": "unknown"}, "code": "partial_failure",
                     "error_type": type(exc).__name__}
            print(json.dumps(error, ensure_ascii=False, sort_keys=True), file=sys.stdout, flush=True)
            return 5
        # Diagnosable failure receipt: stage, exception type and exit code only;
        # never raw stderr, commands or credentials.
        stage_name = _STAGE["name"]
        exit_code = getattr(exc, "returncode", None)
        print(json.dumps({"event": "scheduler_failed", "stage": stage_name,
                          "error_type": type(exc).__name__,
                          "exit_code": exit_code if isinstance(exit_code, int) else None,
                          "checked_at": datetime.now(timezone.utc).isoformat()},
                         ensure_ascii=False), file=sys.stderr, flush=True)
        print("Scheduler stopped: " + type(exc).__name__ + " at " + stage_name, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
