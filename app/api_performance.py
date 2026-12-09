"""Low-overhead, sampled API timing with bounded asynchronous log writes."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import json
import logging
from logging.handlers import QueueHandler, QueueListener, RotatingFileHandler
import queue
from pathlib import Path
import time
import uuid

_current: ContextVar[dict | None] = ContextVar("api_performance", default=None)
_sequence = 0
_logger = logging.getLogger("api.performance")
_listener = None


class _DroppingQueueHandler(QueueHandler):
    def enqueue(self, record):
        try:
            self.queue.put_nowait(record)
        except queue.Full:
            pass


def configure():
    global _listener
    if _logger.handlers:
        return
    root = Path(__file__).resolve().parents[1]
    path = root / "logs" / "api-performance.log"
    path.parent.mkdir(parents=True, exist_ok=True)
    output = RotatingFileHandler(path, maxBytes=10 * 1024 * 1024, backupCount=3,
                                 encoding="utf-8", delay=True)
    output.setFormatter(logging.Formatter("%(message)s"))
    pending = queue.Queue(maxsize=1000)
    _logger.addHandler(_DroppingQueueHandler(pending))
    _logger.setLevel(logging.INFO)
    _logger.propagate = False
    _listener = QueueListener(pending, output, respect_handler_level=True)
    _listener.start()


def begin(request_id: str | None = None):
    return {"request_id": request_id or uuid.uuid4().hex,
            "started": time.perf_counter(), "auth_ms": 0.0, "db_ms": 0.0,
            "file_ms": 0.0, "aggregation_ms": 0.0, "lock_wait_ms": 0.0,
            "forge_requests": 0, "forge_ms": 0.0,
            "git_subprocesses": 0, "git_ms": 0.0, "cache_hits": 0,
            "generation": None}


def bind(metrics):
    return _current.set(metrics)


def reset(token):
    _current.reset(token)


def record(name: str, elapsed_ms: float):
    data = _current.get()
    if data is not None and name in data:
        data[name] += max(0.0, elapsed_ms)


def increment(name: str, amount: int = 1):
    data = _current.get()
    if data is not None and name in data:
        data[name] += amount


def set_generation(value):
    data = _current.get()
    if data is not None and isinstance(value, str):
        data["generation"] = value


@contextmanager
def measure(name: str):
    started = time.perf_counter()
    try:
        yield
    finally:
        record(name, (time.perf_counter() - started) * 1000)


def finish(metrics, *, route: str, status: int):
    global _sequence
    total = (time.perf_counter() - metrics["started"]) * 1000
    metrics["total_ms"] = round(total, 3)
    metrics["route"] = route[:180]
    metrics["status"] = status
    _sequence += 1
    if status >= 400 or total >= 100 or _sequence % 100 == 0:
        fields = {key: round(value, 3) if key.endswith("_ms") else value
                  for key, value in metrics.items() if key != "started"}
        _logger.info(json.dumps(fields, ensure_ascii=False, separators=(",", ":")))
    return total


configure()
