"""Periodic reconciliation for administrator-configured GitHub adapters."""

import json
import os
from pathlib import Path
import stat
from threading import Thread
import time

from .github import poll, read_token

# GitHub stays on the historical minute. Gitea uses a shorter normal interval.
# Failure backoff is shared and does not follow the success interval.
FAILURE_FLOOR = 60
FAILURE_CAP = 900


def _bounded_seconds(name, default):
    raw = os.environ.get(name, "").strip()
    if not raw.isdigit():
        return default
    value = int(raw)
    if value < 5 or value > 300:
        return default
    return value


def normal_interval(provider=None):
    """Seconds between successful issue polls. Gitea defaults to 10 and is configurable."""
    kind = provider if provider is not None else os.environ.get("APP_FORGE_PROVIDER", "")
    if str(kind).strip().lower() == "gitea":
        return _bounded_seconds("APP_GITEA_POLL_SECONDS", 10)
    return _bounded_seconds("APP_ISSUE_POLL_SECONDS", 60)


def failure_wait(previous):
    """Return the wait for this failure and the seed for the next one."""
    waited = previous if previous >= FAILURE_FLOOR else FAILURE_FLOOR
    return waited, min(waited * 2, FAILURE_CAP)


def schedule(kind, last_polled_at=None):
    """Describe the existing poll. This is not a second scheduler."""
    if kind not in {"github", "gitea"}:
        return None
    seconds = normal_interval(kind)
    return {
        "provider": kind,
        "interval_seconds": seconds,
        "last_polled_at": last_polled_at if isinstance(last_polled_at, str) else None,
        "next_trigger": (
            f"成功后每 {seconds} 秒轮询开放议题；失败从 {FAILURE_FLOOR} 秒加倍退避，最长 {FAILURE_CAP} 秒"
        ),
    }


def load_sources(path):
    details = path.lstat()
    if (not stat.S_ISREG(details.st_mode) or details.st_uid != os.getuid()
            or details.st_mode & 0o077 or details.st_size > 32_768):
        raise RuntimeError("unsafe GitHub poll configuration")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, list) or len(data) > 128:
        raise RuntimeError("invalid GitHub poll configuration")
    sources = []
    for item in data:
        if (not isinstance(item, dict) or set(item) - {"app_token", "github_token"}
                or "app_token" not in item
                or any(not isinstance(value, str) or not Path(value).is_absolute()
                       for value in item.values())):
            raise RuntimeError("invalid GitHub poll credential reference")
        sources.append((Path(item["app_token"]), Path(item["github_token"]) if "github_token" in item else None))
    return sources


def reconcile(socket, sources, stop, *, poll_once=poll, clock=time.monotonic):
    """Resume at the durable cursor and back off failed sources independently."""
    next_poll = [0] * len(sources)
    delays = [60] * len(sources)
    while not stop.is_set():
        for index, (application, github) in enumerate(sources):
            if stop.is_set():
                return
            if clock() < next_poll[index]:
                continue
            try:
                token = read_token(application)
                upstream = read_token(github) if github else None
                poll_once(socket, token, upstream)
            except (OSError, RuntimeError, ValueError) as error:
                delay, delays[index] = failure_wait(delays[index])
                print(f"agent-service: GitHub adapter {index + 1} failed ({type(error).__name__}); retry in {delay}s",
                      flush=True)
            else:
                delay = delays[index] = normal_interval()
            next_poll[index] = clock() + delay
        stop.wait(1)


def start_polling(socket, sources, stop):
    thread = Thread(target=reconcile, args=(socket, sources, stop), daemon=True, name="github-poll")
    thread.start()
    return thread
