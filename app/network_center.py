"""Network center backend (W13-A): real probe matrix, classification and history.

Reads and reports only. The independent Clash self-healing service keeps
ownership of node detection, selection and switching (user-confirmed); this
module probes actual consumer paths, classifies failures and keeps a bounded
history for the network page. It never changes system proxy, TUN, DNS or
Tunnel settings, and never stores credentials or proxy bodies.
"""
from __future__ import annotations

import json
import os
import ssl
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HISTORY = ROOT / "logs" / "network-center.json"
MAX_HISTORY = 200
TIMEOUT = 8
PROBE_BYTES = 4096

TARGETS = {
    "github-api": {"url": "https://api.github.com/rate_limit", "consumer": "github"},
    "github-git": {"url": "https://github.com", "consumer": "git"},
    "pypi": {"url": "https://pypi.org/simple/", "consumer": "pip"},
    "npm": {"url": "https://registry.npmjs.org/", "consumer": "npm"},
    "base-origin": {"url": "https://base.layho.com/", "consumer": "web"},
}
CLASSES = ("ok", "tls", "timeout", "http", "dns", "refused", "unknown")


def proxy_url():
    from app.github_budget import github_proxy_url
    try:
        return github_proxy_url()
    except urllib.error.URLError:
        return None


def _probe(url, proxy, timeout=TIMEOUT):
    started = time.monotonic()
    try:
        handlers = []
        if proxy:
            handlers.append(urllib.request.ProxyHandler({"https": proxy, "http": proxy}))
        else:
            handlers.append(urllib.request.ProxyHandler({}))
        handlers.append(urllib.request.HTTPSHandler(context=ssl.create_default_context()))
        opener = urllib.request.build_opener(*handlers)
        request = urllib.request.Request(url, headers={"User-Agent": "base-network-center"})
        with opener.open(request, timeout=timeout) as response:
            response.read(PROBE_BYTES)
            code = response.getcode()
            # Any HTTP response means the path is reachable; the code is
            # reported as evidence, connectivity failures are the URL errors.
            return {"state": "ok", "code": code,
                    "latency_ms": round((time.monotonic() - started) * 1000)}
    except urllib.error.HTTPError as error:
        return {"state": "http", "code": error.code,
                "latency_ms": round((time.monotonic() - started) * 1000)}
    except urllib.error.URLError as error:
        reason = getattr(error, "reason", None)
        class_name = type(reason).__name__ if reason else "URLError"
        if isinstance(reason, TimeoutError):
            state = "timeout"
        elif isinstance(reason, ssl.SSLError):
            state = "tls"
        elif isinstance(reason, ConnectionRefusedError):
            state = "refused"
        elif isinstance(reason, OSError) and getattr(reason, "errno", None) in (8, -2, -3, -5):
            state = "dns"
        else:
            state = "unknown"
        return {"state": state, "detail": class_name,
                "latency_ms": round((time.monotonic() - started) * 1000)}
    except (TimeoutError, OSError, ssl.SSLError) as error:
        state = "timeout" if isinstance(error, TimeoutError) else "tls" if isinstance(error, ssl.SSLError) else "unknown"
        return {"state": state, "detail": type(error).__name__,
                "latency_ms": round((time.monotonic() - started) * 1000)}


def probe_all(proxy=None):
    proxy = proxy if proxy is not None else proxy_url()
    results = {}
    for name, target in TARGETS.items():
        results[name] = {**target, "proxy": bool(proxy), "mode": "proxy" if proxy else "direct",
                         **_probe(target["url"], proxy)}
    return {"schema": 1, "observed_at": int(time.time()),
            "proxy": proxy, "targets": results}


def read_history():
    try:
        data = json.loads(HISTORY.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) and isinstance(data.get("entries"), list) else {"entries": []}
    except (OSError, ValueError):
        return {"entries": []}


def record_probe(result):
    history = read_history()
    entries = history["entries"][-MAX_HISTORY + 1:]
    entries.append({"at": result["observed_at"],
                    "proxy": result["proxy"],
                    "summary": {name: target["state"] for name, target in result["targets"].items()}})
    HISTORY.parent.mkdir(parents=True, exist_ok=True)
    staged = HISTORY.with_name(HISTORY.name + ".staging")
    staged.write_text(json.dumps({"schema": 1, "entries": entries}, ensure_ascii=False))
    os.replace(staged, HISTORY)
    return entries


def snapshot():
    """One bounded full pass: probe, persist and return history + latest."""
    result = probe_all()
    entries = record_probe(result)
    return {"latest": result, "history": entries[-50:]}
