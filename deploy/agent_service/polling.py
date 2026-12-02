"""Periodic reconciliation for administrator-configured GitHub adapters."""

import json
import os
from pathlib import Path
import stat
from threading import Thread
import time

from .github import poll, read_token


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
                delay = delays[index]
                delays[index] = min(delay * 2, 900)
                print(f"agent-service: GitHub adapter {index + 1} failed ({type(error).__name__}); retry in {delay}s",
                      flush=True)
            else:
                delay = delays[index] = 60
            next_poll[index] = clock() + delay
        stop.wait(1)


def start_polling(socket, sources, stop):
    thread = Thread(target=reconcile, args=(socket, sources, stop), daemon=True, name="github-poll")
    thread.start()
    return thread
