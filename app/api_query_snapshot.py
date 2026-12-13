"""Atomic, identity-bound projections consumed by ordinary API GET routes.

Writers run from the existing development-task synchronization worker. Web
requests only call ``read`` and never wait for the worker lock or perform
Forge/Git work to reconstruct a missing projection.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import tempfile
import time
import uuid

from . import release_acceptance
from . import api_performance

SCHEMA_VERSION = 1
MAX_AGE_SECONDS = 600
RUNTIME_STATE = "runtime-state.json"
MODULE_NAMES = ("tasks", "pr_tracking", "release_notes", "deployment",
                "capabilities", "notifications", "feedback_issue_states", "version")


def cache_path(folder: Path) -> Path:
    return folder / "api-query-snapshot.json"


def read_current() -> dict | None:
    """Read the current environment generation without upstream requests."""
    from . import development_tasks
    try:
        expected = identity()
    except (release_acceptance.AcceptanceError, OSError, ValueError, TypeError):
        return None
    snapshot = read(development_tasks.CACHE_PATH.parent, expected=expected)
    if snapshot is None:
        return None
    folder = development_tasks.CACHE_PATH.parent
    if snapshot.get("age_seconds", 0) > MAX_AGE_SECONDS:
        statuses = dict(snapshot.get("module_statuses") or {})
        for name in MODULE_NAMES:
            prior = dict(statuses.get(name) or {})
            statuses[name] = {**prior, "state": "degraded", "stale": True,
                              "sanitized_error": prior.get("sanitized_error") or "SnapshotExpired"}
        snapshot.update(module_statuses=statuses, stale=True, sync_state="degraded",
                        sanitized_error="SnapshotExpired")
    else:
        snapshot = _initialize_module_statuses(snapshot)
    snapshot = _apply_runtime_binding(snapshot, folder)
    worker = _worker_status(folder)
    if worker.get("state") in {"failed", "interrupted"}:
        snapshot = _mark_worker_failure(snapshot, worker)
    return snapshot


def _initialize_module_statuses(snapshot: dict) -> dict:
    """Upgrade pre-module snapshots using each projection's own validity flags."""
    if isinstance(snapshot.get("module_statuses"), dict) and snapshot["module_statuses"]:
        return snapshot
    stamp = snapshot.get("synced_at")
    root_error = snapshot.get("sanitized_error")
    tracking = snapshot.get("pr_tracking") if isinstance(snapshot.get("pr_tracking"), dict) else {}
    release = snapshot.get("release_notes") if isinstance(snapshot.get("release_notes"), dict) else {}
    acceptance = release.get("acceptance") if isinstance(release.get("acceptance"), dict) else {}
    capabilities = snapshot.get("capabilities") if isinstance(snapshot.get("capabilities"), dict) else {}
    notifications = snapshot.get("notification_stats") if isinstance(snapshot.get("notification_stats"), dict) else {}
    feedback = snapshot.get("feedback_issue_states") if isinstance(snapshot.get("feedback_issue_states"), dict) else {}
    issue_poll = snapshot.get("issue_poll") if isinstance(snapshot.get("issue_poll"), dict) else {}
    runtime_version = snapshot.get("runtime_version") if isinstance(snapshot.get("runtime_version"), dict) else {}
    deploy_status = snapshot.get("deploy_status") if isinstance(snapshot.get("deploy_status"), dict) else {}
    publication_unknown = root_error == "PublicationEvidenceUnknown" or tracking.get("projection_stale") is True
    statuses = {
        "tasks": {"stale": bool(issue_poll.get("state") in {"failed", "interrupted"}
                                      or root_error == "IssueSyncUnavailable")},
        "pr_tracking": {"stale": bool(tracking.get("stale", True) or publication_unknown)},
        "release_notes": {"stale": bool(publication_unknown or root_error == "ReleaseEvidenceUnknown"
                                             or acceptance.get("state") == "unknown"
                                             or acceptance.get("stale") is True)},
        "deployment": {"stale": (not bool(snapshot.get("running_sha"))
                                    or deploy_status.get("running_sha") not in (None, snapshot.get("running_sha")))},
        "version": {"stale": (not bool(runtime_version)
                                or runtime_version.get("running_sha") not in (None, snapshot.get("running_sha")))},
        "capabilities": {"stale": bool(capabilities.get("stale", True))},
        "notifications": {"stale": bool(notifications.get("stale", True))},
        "feedback_issue_states": {"stale": bool(feedback.get("stale", True))},
    }
    output = {}
    for name, status in statuses.items():
        stale = status["stale"]
        output[name] = {"state": "degraded" if stale else "success", "stale": stale,
                        "last_attempt_at": snapshot.get("last_attempt_at"),
                        "last_success_at": None if stale else stamp,
                        "sanitized_error": "PublicationEvidenceUnknown" if publication_unknown
                        and name in {"pr_tracking", "release_notes"} else None}
    return {**snapshot, "module_statuses": output}


def runtime_state_path(folder: Path) -> Path:
    return folder / RUNTIME_STATE


def publish_runtime_state(folder: Path | None = None, *, running_sha: str | None = None,
                          version: str | None = None, pid: int | None = None) -> dict:
    """Persist identity from the serving Web process for its sibling workers."""
    if folder is None:
        from . import development_tasks
        folder = development_tasks.CACHE_PATH.parent
    sha = running_sha if running_sha is not None else os.getenv("APP_RUNNING_SHA", "")
    data = {"schema": 1, "running_sha": sha, "version": version or "",
            "pid": os.getpid() if pid is None else pid,
            "started_at": datetime.now(timezone.utc).isoformat()}
    if not re.fullmatch(r"[0-9a-f]{40}", sha) or type(data["pid"]) is not int or data["pid"] <= 0:
        raise ValueError("Invalid runtime identity")
    folder.mkdir(parents=True, exist_ok=True)
    path = runtime_state_path(folder)
    fd, temp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=folder)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, separators=(",", ":"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, path)
    finally:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass
    return data


def active_runtime(folder: Path | None = None) -> dict | None:
    """Return the live Web process identity; a dead PID cannot authorize sync output."""
    if folder is None:
        from . import development_tasks
        folder = development_tasks.CACHE_PATH.parent
    try:
        data = json.loads(runtime_state_path(folder).read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None
        pid = data.get("pid")
        if (data.get("schema") != 1 or not isinstance(data.get("running_sha"), str)
                or not re.fullmatch(r"[0-9a-f]{40}", data["running_sha"])
                or type(pid) is not int or pid <= 0):
            return None
        try:
            os.kill(pid, 0)
        except OSError:
            return None
        return data
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def module_status(snapshot: dict, name: str) -> dict:
    statuses = snapshot.get("module_statuses") if isinstance(snapshot, dict) else None
    value = statuses.get(name) if isinstance(statuses, dict) else None
    if isinstance(value, dict):
        return value
    legacy_stale = bool(snapshot.get("stale", True)) if isinstance(snapshot, dict) else True
    return {"state": "degraded" if legacy_stale else "success", "stale": legacy_stale,
            "sanitized_error": snapshot.get("sanitized_error") if legacy_stale else None}


def projection_health(module_statuses: dict) -> tuple[bool, str | None]:
    """Summarize validity without propagating one module's failure to peers."""
    degraded = []
    statuses = module_statuses if isinstance(module_statuses, dict) else {}
    for name in MODULE_NAMES:
        status = statuses.get(name)
        if (not isinstance(status, dict) or status.get("state") != "success"
                or status.get("stale") is not False):
            degraded.append(status if isinstance(status, dict) else {})
    if not degraded:
        return False, None
    error = next((status.get("sanitized_error") for status in degraded
                  if isinstance(status.get("sanitized_error"), str)
                  and status["sanitized_error"]), None)
    return True, error or "ModuleProjectionDegraded"


def module_projection_status(*, stale: bool, error: str | None, attempt_at: str,
                             success_at: str, previous: dict | None,
                             retry_at: str | None = None) -> dict:
    """Persist per-module failure and recovery evidence with each generation."""
    prior = previous if isinstance(previous, dict) else {}
    try:
        failures = int(prior.get("consecutive_failures", 0) or 0)
    except (TypeError, ValueError, OverflowError):
        failures = 0
    failures = min(10, max(0, failures))
    degraded = stale is True
    return {
        "state": "degraded" if degraded else "success",
        "stale": degraded,
        "last_attempt_at": attempt_at,
        "last_success_at": prior.get("last_success_at") if degraded else success_at,
        "last_failure_at": attempt_at if degraded else prior.get("last_failure_at"),
        "consecutive_failures": min(10, failures + 1) if degraded else 0,
        "next_retry_at": retry_at if degraded and isinstance(retry_at, str) else None,
        "sanitized_error": (error if isinstance(error, str) and error else
                             "ModuleProjectionUnavailable" if degraded else None),
    }


def _apply_runtime_binding(snapshot: dict, folder: Path) -> dict:
    active = active_runtime(folder)
    current_sha = (active or {}).get("running_sha") or os.getenv("APP_RUNNING_SHA", "")
    observed_sha = snapshot.get("running_sha")
    if not re.fullmatch(r"[0-9a-f]{40}", current_sha) or observed_sha == current_sha:
        return snapshot
    statuses = dict(snapshot.get("module_statuses") or {})
    # Task, Agent, feedback and PR source snapshots remain usable. Only
    # projections whose meaning is tied to the executing build are stale.
    for name in ("release_notes", "deployment", "version"):
        prior = dict(statuses.get(name) or {})
        statuses[name] = {**prior, "state": "degraded", "stale": True,
                          "sanitized_error": "RuntimeShaMismatch"}
    snapshot.update(module_statuses=statuses, runtime_sha_mismatch=True,
                    stale=True, sync_state="degraded", sanitized_error="RuntimeShaMismatch")
    return snapshot


def _worker_status(folder: Path) -> dict:
    try:
        path = folder / "task-sync-status.json"
        if path.stat().st_size > 65536:
            return {"state": "unknown"}
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {"state": "unknown"}
        if data.get("state") in {"queued", "running"}:
            stamp = datetime.fromisoformat(data["updated_at"])
            if stamp.tzinfo is not None and datetime.now(timezone.utc) - stamp > timedelta(minutes=15):
                return {**data, "state": "interrupted"}
        return data
    except (OSError, ValueError, TypeError):
        return {"state": "unknown"}


def _mark_worker_failure(snapshot: dict, worker: dict) -> dict:
    phase = worker.get("phase")
    affected = {
        "issues": ("tasks",), "pulls": ("tasks",),
        "publication_history": ("pr_tracking", "release_notes", "deployment"),
        "feedback_states": ("feedback_issue_states",),
        "agent_capabilities": ("capabilities", "notifications"),
        "release_projection": ("release_notes",), "deployment": ("deployment",),
        "version": ("version",), "runtime_identity": ("release_notes", "deployment", "version"),
    }.get(phase, ("tasks", "pr_tracking", "release_notes"))
    statuses = dict(snapshot.get("module_statuses") or {})
    failed_at = worker.get("updated_at") or worker.get("finished_at") or worker.get("started_at")
    for name in affected:
        prior = dict(statuses.get(name) or {})
        same_failure = isinstance(failed_at, str) and prior.get("last_failure_at") == failed_at
        try:
            failures = max(0, int(prior.get("consecutive_failures", 0) or 0))
        except (TypeError, ValueError, OverflowError):
            failures = 0
        statuses[name] = {**prior, "state": "degraded", "stale": True,
                          "last_attempt_at": worker.get("started_at") or prior.get("last_attempt_at"),
                          "last_failure_at": failed_at or prior.get("last_failure_at"),
                          "consecutive_failures": failures if same_failure else min(10, failures + 1),
                          "next_retry_at": worker.get("retry_at"),
                          "sanitized_error": worker.get("reason") or "BackgroundSyncFailed",
                          "failure_phase": phase}
    snapshot.update(module_statuses=statuses, stale=True, sync_state="degraded",
                    sanitized_error="BackgroundSyncFailed", worker_state=worker.get("state"),
                    worker_phase=phase)
    return snapshot


def _sync_state(folder: Path) -> str:
    """Read the worker's tiny status file without importing or waiting on it."""
    try:
        path = folder / "task-sync-status.json"
        if path.stat().st_size > 65536:
            return "unknown"
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return "unknown"
        state = data.get("state")
        if state in {"queued", "running"}:
            stamp = datetime.fromisoformat(data["updated_at"])
            if stamp.tzinfo is None:
                return "unknown"
            if datetime.now(timezone.utc) - stamp > timedelta(minutes=15):
                return "interrupted"
        return state if isinstance(state, str) else "unknown"
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return "unknown"


def identity(repository: str | None = None) -> dict:
    from . import pr_tracking

    target = pr_tracking.target()
    repo = repository or (target[0] if target else None)
    try:
        instance = release_acceptance.forge_base()
    except release_acceptance.AcceptanceError:
        instance = "invalid"
    return {
        "provider": release_acceptance.forge_provider(),
        "instance": instance,
        "repository": repo,
        "environment": target[1] if target else ("preview" if os.getenv("APP_BASE_PREVIEW") == "1" else "main"),
        "public_origin": os.getenv("APP_PUBLIC_ORIGIN", ""),
    }


def read(folder: Path, *, expected: dict | None = None) -> dict | None:
    """Read a complete matching generation without locking or doing I/O upstream."""
    started = time.perf_counter()
    try:
        path = cache_path(folder)
        if path.stat().st_size > 32 * 1024 * 1024:
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        stamp = datetime.fromisoformat(data["synced_at"])
        if (stamp.tzinfo is None or type(data.get("schema_version")) is not int
                or data.get("schema_version") != SCHEMA_VERSION
                or not isinstance(data.get("generation"), str)
                or not re.fullmatch(r"[0-9a-f]{32}", data["generation"])
                or not isinstance(data.get("tasks"), list)
                or not isinstance(data.get("pr_tracking"), dict)
                or not isinstance(data.get("release_notes"), dict)
                or not isinstance(data.get("stale"), bool)
                or data.get("sync_state") not in {"success", "degraded"}):
            return None
        if not isinstance(data.get("provider"), str) or not isinstance(data.get("instance"), str):
            return None
        actual_identity = {key: data.get(key) for key in (
            "provider", "instance", "repository", "environment", "public_origin")}
        if expected is not None and actual_identity != expected:
            return None
        age = max(0, (datetime.now(timezone.utc) - stamp.astimezone(timezone.utc)).total_seconds())
        api_performance.increment("cache_hits")
        api_performance.set_generation(data["generation"])
        return {**data, "stale": bool(data.get("stale") or age > MAX_AGE_SECONDS),
                "age_seconds": int(age)}
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None
    finally:
        api_performance.record("file_ms", (time.perf_counter() - started) * 1000)


def write(folder: Path, data: dict) -> dict:
    """Atomically publish a complete API generation from the sync worker."""
    folder.mkdir(parents=True, exist_ok=True)
    modules = data.get("module_statuses") if isinstance(data.get("module_statuses"), dict) else {}
    payload = {**data, "module_statuses": modules, "schema_version": SCHEMA_VERSION,
               "generation": uuid.uuid4().hex,
               "synced_at": datetime.now(timezone.utc).isoformat(),
               "last_attempt_at": data.get("last_attempt_at") or datetime.now(timezone.utc).isoformat(),
               "stale": bool(data.get("stale")),
               "sync_state": "degraded" if data.get("stale") else "success",
               "sanitized_error": data.get("sanitized_error")}
    path = cache_path(folder)
    fd, temp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=folder)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, separators=(",", ":"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, path)
    finally:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass
    return payload
