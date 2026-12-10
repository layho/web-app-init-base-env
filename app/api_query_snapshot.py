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
    if _sync_state(development_tasks.CACHE_PATH.parent) in {"failed", "interrupted"}:
        snapshot["stale"] = True
        snapshot["sync_state"] = "degraded"
        snapshot["sanitized_error"] = "BackgroundSyncFailed"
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
        "environment": "preview" if os.getenv("APP_BASE_PREVIEW") == "1" else "main",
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
    payload = {**data, "schema_version": SCHEMA_VERSION,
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
