"""Read-only, per-application summary of the Mac mini foundation upgrade scheduler.

No REST calls, token reads, arbitrary paths, service mutations or other app data.
The scheduler writes private 0600 JSON under a user-owned 0700 directory.
"""
import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path
import re
import stat

SCHED_ROOT = Path.home() / ".local/share/macmini-foundation-upgrades"
SHA = re.compile(r"[0-9a-f]{40}\Z")
REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,38}/[A-Za-z0-9][A-Za-z0-9_.-]{0,99}\Z")
STATES = {"current", "blocked", "closed_pr", "waiting_adoption", "no_main", "upgrade_pending",
          "draft_created", "error", "upgrade_merged", "upgrade_waiting_verification",
          "upgrade_review_required", "upgrade_replaced", "upgrade_admitted", "upgrade_repair_linked"}
ACTIONS = {"plan_latest_on_next_tick", "wait_for_exact_candidate", "wait_for_repair", "review", "retry", "none"}
MODULE = re.compile(r"deploy(?:\.[A-Za-z_][A-Za-z0-9_]{0,40}){0,4}\Z")
EXIT_CODE = re.compile(r"[1-9][0-9]{0,2}\Z")
TOKEN = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,79}\Z")
MAX_AGE = 15 * 60


def private_json(path, default):
    # Check parent ownership before opening any potentially sensitive file.
    try:
        parent = SCHED_ROOT.lstat()
        if (not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.getuid()
                or parent.st_mode & 0o077):
            return default
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "r", encoding="utf-8") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or info.st_mode & 0o077 or info.st_size > 32768):
                return default
            return json.load(stream)
    except (OSError, ValueError, UnicodeError):
        return default


def safe_sha(value):
    return value if isinstance(value, str) and SHA.fullmatch(value) else None


def checked_time(value):
    if not isinstance(value, str):
        return None, True
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            raise ValueError("timezone missing")
        seconds = (datetime.now(timezone.utc) - dt).total_seconds()
        if not -300 <= seconds <= MAX_AGE:
            return value, True
        return value, False
    except ValueError:
        return None, True


def allowed_pr_url(repo, value):
    """Keep this app's GitHub or configured Gitea pull URL. Drop every other host."""
    if not isinstance(value, str) or len(value) > 300:
        return None
    if re.fullmatch(r"https://github\.com/" + re.escape(repo) + r"/pull/[1-9]\d*", value):
        return value
    roots = ["http://127.0.0.1:3000", "https://git.layho.com"]
    configured = os.getenv("APP_FORGE_BASE_URL", "").strip().rstrip("/")
    if configured.endswith("/api/v1"):
        root = configured[:-len("/api/v1")]
        if re.fullmatch(r"https?://(?:[A-Za-z0-9.-]+|\[[0-9A-Fa-f:]+\])(?::[0-9]{1,5})?", root):
            roots.append(root)
    number_at = None
    for root in roots:
        prefix = root.rstrip("/") + "/" + repo + "/pulls/"
        if value.startswith(prefix) and re.fullmatch(r"[1-9]\d*", value[len(prefix):]):
            number_at = value
            break
    return number_at


def safe_token(value):
    return value if isinstance(value, str) and TOKEN.fullmatch(value) else None


def _display_path(path):
    """A panel path cannot break a line or carry a repair-issue marker."""
    if not path or len(path) > 180 or path.startswith("/") or ".." in Path(path).parts:
        return False
    if "upgrade-conflict:" in path or "upgrade-failure-head:" in path:
        return False
    for char in path:
        code = ord(char)
        if code < 32 or code == 127 or code in (0x85, 0x2028, 0x2029):
            return False
    return True


def snapshot(app_root):
    result = {"registered": False, "mode": "unregistered", "state": "unavailable",
              "checked_at": None, "stale": True, "pr_url": None,
              "target_sha": None, "app_sha": None, "review_count": None, "blocked_files": [],
              "reason": None, "next_action": None, "last_success_at": None,
              "pending_target_sha": None, "repair_owner": None, "repair_issue": None,
              "failure_module": None, "repair_exit": None}
    try:
        meta = json.loads((app_root / ".app-init.json").read_text(encoding="utf-8"))
        repo = meta["repository"]
        if not isinstance(repo, str) or not REPO.fullmatch(repo):
            return result
    except (OSError, ValueError, TypeError, KeyError):
        return result
    reg = private_json(SCHED_ROOT / "registry.json", None)
    if not isinstance(reg, dict) or reg.get("schema") != 1 or not isinstance(reg.get("apps"), dict):
        return result
    entry = reg["apps"].get(repo)
    if not isinstance(entry, dict) or entry.get("mode") not in {"create", "observe"}:
        return result
    mode = entry["mode"]
    result.update(registered=True, mode=mode, state="awaiting_first_check")
    digest = hashlib.sha256(repo.encode()).hexdigest()
    status = private_json(SCHED_ROOT / ("status-" + digest + ".json"), None)
    if not isinstance(status, dict) or status.get("schema") != 1 or status.get("repository") != repo:
        return result
    if status.get("mode") != mode or status.get("state") not in STATES:
        return result
    checked, stale = checked_time(status.get("checked_at"))
    raw_url = allowed_pr_url(repo, status.get("pr_url"))
    state_name = status["state"]
    reason = safe_token(status.get("promotion_reason")) or safe_token(status.get("reason"))
    next_action = status.get("next_action") if status.get("next_action") in ACTIONS else None
    if state_name in {"upgrade_replaced", "closed_pr"}:
        raw_url = None
    elif state_name in {"draft_created", "upgrade_pending"} and raw_url is None:
        state_name = "upgrade_review_required"
        reason = "invalid_pr_url"
        next_action = "review"
    review = status.get("review_count")
    files = []
    for entry in status.get("blocked_files", []) if isinstance(status.get("blocked_files"), list) else []:
        if not isinstance(entry, dict) or len(files) >= 100:
            break
        path, action = entry.get("path"), entry.get("action")
        if (isinstance(path, str) and _display_path(path) and action in {"conflict", "review"}):
            item = {"path": path, "action": action}
            file_reason = entry.get("reason")
            if isinstance(file_reason, str) and TOKEN.fullmatch(file_reason):
                item["reason"] = file_reason
            files.append(item)
    pending = (safe_sha(status.get("pending_target_sha")) or safe_sha(status.get("replaced_target_sha"))
               or safe_sha(status.get("promoted_target_sha")))
    success = status.get("last_success_at")
    success_text = success if isinstance(success, str) and len(success) <= 40 else None
    owner = status.get("repair_owner")
    issue = status.get("repair_issue")
    module = status.get("failure_module")
    exit_code = status.get("repair_exit")
    show_files = state_name in {"blocked", "upgrade_repair_linked", "upgrade_review_required", "error"}
    result.update(state=state_name, checked_at=checked, stale=stale,
                  pr_url=raw_url, target_sha=safe_sha(status.get("target_sha")),
                  app_sha=safe_sha(status.get("app_sha")), blocked_files=files if show_files else [],
                  review_count=review if type(review) is int and 0 <= review <= 1000 else None,
                  reason=reason,
                  next_action=next_action,
                  last_success_at=success_text, pending_target_sha=pending,
                  repair_owner=owner if owner in {"foundation", "application", "operator", "unknown"} else None,
                  repair_issue=issue if type(issue) is int and 0 < issue <= 1_000_000_000 else None,
                  failure_module=module if isinstance(module, str) and MODULE.fullmatch(module) else None,
                  repair_exit=exit_code if isinstance(exit_code, str) and EXIT_CODE.fullmatch(exit_code) else None)
    return result
